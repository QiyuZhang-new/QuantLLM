"""Scenario generators: golden, smoke_market, task_mix, warm_cache, market100, classroom (§8.1, §8.6, §15.2)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from tokenx.config import FIXTURES_DIR, ResolvedConfig, load_contracts_catalog
from tokenx.execution.meter import EndpointSpec
from tokenx.simulation.rng import det_randint


def load_workload_items(workload_id: str) -> List[Dict[str, Any]]:
    if workload_id == "classroom-code-100":
        p = FIXTURES_DIR / "workloads" / "classroom_code_100.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))["items"]
    if workload_id == "task-mix-4":
        return [
            {
                "item_id": f"mix-{i}",
                "prompt_digest": f"mix-prompt-{i}",
                "input_tokens": 600,
                "cached_tokens": 0,
                "output_cap": 100,
                "output_tokens": 100,
                "latency_ms": 1000,
                "bound_mode": "EXACT_FIXTURE",
            }
            for i in range(1, 5)
        ]
    # Standard synthetic background item: 500 uncached + 1000 cached + 100 output = 1000 IC exact!
    return [
        {
            "item_id": "std-1",
            "prompt_digest": "std-bg-item",
            "input_tokens": 1500,
            "cached_tokens": 1000,
            "output_cap": 100,
            "output_tokens": 100,
            "latency_ms": 5000,
            "bound_mode": "EXACT_FIXTURE",
        }
    ]


def build_default_endpoints(cfg: ResolvedConfig) -> Dict[str, EndpointSpec]:
    """Build internal instrument endpoints + external mock endpoints from contracts.yaml."""
    eps: Dict[str, EndpointSpec] = {}
    catalog = load_contracts_catalog()
    ext_by_id = {e["endpoint_id"]: e for e in catalog.get("external_endpoints", [])}

    for inst in cfg.instruments:
        eps[f"internal:{inst.id}"] = EndpointSpec(
            endpoint_id=f"internal:{inst.id}",
            model=inst.model,
            source="INTERNAL",
            instrument_id=inst.id,
            quality_code_bps=inst.quality_code_bps,
            quality_doc_bps=inst.quality_doc_bps,
            quality_batch_bps=inst.quality_batch_bps,
            context_length=inst.context_length,
            max_completion_tokens=inst.max_completion_tokens,
            latency_ms=20000,
            rpm=cfg.rate["rpm"],
            tpm=cfg.rate["tpm"],
            max_inflight=cfg.rate["max_inflight"],
            healthy=True,
            quote_id=f"q-int-{inst.id}",
        )
        if inst.external_model and inst.external_model in ext_by_id:
            raw = ext_by_id[inst.external_model]
            eps[raw["endpoint_id"]] = EndpointSpec(
                endpoint_id=raw["endpoint_id"],
                model=raw["model"],
                source="EXTERNAL",
                instrument_id=None,
                in_u_per_mtok=int(raw["in_u_per_mtok"]),
                cached_u_per_mtok=int(raw["cached_u_per_mtok"]),
                out_u_per_mtok=int(raw["out_u_per_mtok"]),
                request_u=int(raw.get("request_u", 0)),
                quality_code_bps=int(raw.get("quality_code_bps", inst.quality_code_bps)),
                latency_ms=int(raw.get("latency_ms", 20000)),
                rpm=int(raw.get("rpm", cfg.rate["rpm"])),
                tpm=int(raw.get("tpm", cfg.rate["tpm"])),
                max_inflight=int(raw.get("max_inflight", cfg.rate["max_inflight"])),
                cache_ttl_ms=int(raw.get("cache_ttl_ms", 300000)),
                healthy=True,
                quote_id=f"q-ext-{raw['endpoint_id']}",
            )
    return eps


def build_scenario_plan(cfg: ResolvedConfig, days_override: Optional[int] = None) -> Dict[str, Any]:
    """Generate initial endowments, participant metadata, scripted events, and pre-generated background jobs."""
    scen = cfg.scenario
    tz = ZoneInfo(cfg.timezone)
    plan: Dict[str, Any] = {
        "scenario": scen,
        "endowments": [],       # list of IssueQuota payloads
        "participants": {},     # account_id -> {kind, primary_instrument, daily_mean_tasks}
        "scheduled_items": [],  # list of (ts_ms, priority, kind, payload, timer_id)
        "endpoints": build_default_endpoints(cfg),
        "enable_strategies": False,
        "default_demo_account": None,
    }

    if scen == "paper_live":
        plan["default_demo_account"] = "BUYER"
        if "competition" in cfg.raw:
            for account, assets in cfg.raw["competition"]["accounts"].items():
                for index, inst in enumerate(cfg.instruments):
                    if index == 0 or assets["lots"]:
                        plan["endowments"].append({
                            "account_id": account, "role": "trader", "instrument_id": inst.id,
                            "cash_u": assets["cash_u"] if index == 0 else 0,
                            "qty_ic": assets["lots"] * cfg.lot_ic,
                        })
            return plan
        plan["endowments"] = [
            {"account_id": "BUYER", "role": "trader", "cash_u": 100_000_000,
             "instrument_id": cfg.instruments[0].id, "qty_ic": 0}
        ] + [
            {"account_id": "SELLER", "role": "trader", "cash_u": 0,
             "instrument_id": inst.id, "qty_ic": 100 * cfg.lot_ic}
            for inst in cfg.instruments
        ]
        return plan

    if scen == "smoke_market":
        # Exact §8.6 smoke_market fixture
        # A: 3 lots FAST, B: 4 lots FAST, C: 100,000 u, D: 100,000 u
        plan["endowments"] = [
            {"account_id": "A", "role": "trader", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 3000},
            {"account_id": "B", "role": "trader", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 4000},
            {"account_id": "C", "role": "trader", "cash_u": 100000, "instrument_id": "FAST-202612", "qty_ic": 0},
            {"account_id": "D", "role": "trader", "cash_u": 100000, "instrument_id": "FAST-202612", "qty_ic": 0},
        ]
        # 2026-12-01 Asia/Shanghai timestamps
        day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz)
        t_0856 = int(round(day0.replace(hour=8, minute=56, second=0).timestamp() * 1000))
        t_0901 = int(round(day0.replace(hour=9, minute=1, second=0).timestamp() * 1000))
        t_0902 = int(round(day0.replace(hour=9, minute=2, second=0).timestamp() * 1000))

        plan["scheduled_items"] = [
            # 1. 08:56 BATCH orders: A sell 3@88, B sell 2@90, C buy 3@92, D buy 2@90
            (t_0856 + 1, 40, "PlaceOrder", {"account_id": "A", "client_order_id": "sm-a1", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 88, "qty_lots": 3}, "sm:o1"),
            (t_0856 + 2, 40, "PlaceOrder", {"account_id": "B", "client_order_id": "sm-b1", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 90, "qty_lots": 2}, "sm:o2"),
            (t_0856 + 3, 40, "PlaceOrder", {"account_id": "C", "client_order_id": "sm-c1", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 92, "qty_lots": 3}, "sm:o3"),
            (t_0856 + 4, 40, "PlaceOrder", {"account_id": "D", "client_order_id": "sm-d1", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 90, "qty_lots": 2}, "sm:o4"),
            # 3. 09:01 B sells remaining 2@92 GTC, then C sends 2@93 IOC
            (t_0901 + 1, 40, "PlaceOrder", {"account_id": "B", "client_order_id": "sm-b2", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 92, "qty_lots": 2}, "sm:o5"),
            (t_0901 + 2, 40, "PlaceOrder", {"account_id": "C", "client_order_id": "sm-c2", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "IOC", "post_only": False, "price_ticks": 93, "qty_lots": 2}, "sm:o6"),
            # 4. 09:02 C consumes 1000 IC via standard task
            (t_0902, 50, "ScriptedConsume", {"account_id": "C", "task_id": "sm-task-1", "instrument_id": "FAST-202612", "endpoint_id": "internal:FAST-202612", "input_tokens": 1500, "cached_tokens": 1000, "output_tokens": 100, "reserved_ic": 1000, "deadline_ms": t_0902 + 600_000}, "sm:consume"),
        ]
        plan["default_demo_account"] = "C"
        return plan

    if scen == "golden":
        plan["endowments"] = [
            {"account_id": "A", "role": "trader", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 2000},
            {"account_id": "B", "role": "trader", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 3000},
            {"account_id": "C", "role": "trader", "cash_u": 80000, "instrument_id": "FAST-202612", "qty_ic": 0},
        ]
        plan["default_demo_account"] = "C"
        return plan

    if scen in ("market100", "market300", "classroom"):
        mult = 3 if scen == "market300" else 1
        specs = [
            ("L", 48 * mult, 160, 3, 5, 4),
            ("H", 32 * mult, 200, 7, 9, 8),
            ("B", 12 * mult, 70, 2, 4, 3),
            ("S", 6 * mult, 70, 2, 4, 3),
            ("M", 2 * mult, 20, 0, 0, 0),
        ]
        inst_ids = [i.id for i in cfg.instruments]
        fast_id = inst_ids[0]
        pro_id = inst_ids[1] if len(inst_ids) > 1 else inst_ids[0]

        for prefix, count, init_lots, d_lo, d_hi, d_mean in specs:
            for idx in range(count):
                aid = f"{prefix}{idx:02d}"
                primary = fast_id if (idx % 2 == 0) else pro_id
                plan["endowments"].append({
                    "account_id": aid,
                    "role": "trader",
                    "cash_u": 20_000_000,
                    "instrument_id": primary,
                    "qty_ic": init_lots * cfg.lot_ic,
                })
                plan["participants"][aid] = {
                    "kind": prefix,
                    "primary_instrument": primary,
                    "daily_lo": d_lo,
                    "daily_hi": d_hi,
                    "daily_mean": d_mean,
                }

        # Classroom extras: DEMO (20M u, 0 IC) and DESK (0 u, 60k IC per instrument) per §15.2
        if scen == "classroom":
            plan["endowments"].append({
                "account_id": "DEMO",
                "role": "trader",
                "cash_u": 20_000_000,
                "instrument_id": fast_id,
                "qty_ic": 0,
            })
            plan["endowments"].append({
                "account_id": "DESK",
                "role": "trader",
                "cash_u": 0,
                "instrument_id": fast_id,
                "qty_ic": 60_000,
            })
            if pro_id != fast_id:
                plan["endowments"].append({
                    "account_id": "DESK",
                    "role": "trader",
                    "cash_u": 0,
                    "instrument_id": pro_id,
                    "qty_ic": 60_000,
                })
            plan["default_demo_account"] = "DEMO"

            # Classroom deterministic opening liquidity per §15.2 table
            day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz)
            t_085601 = int(round(day0.replace(hour=8, minute=56, second=1).timestamp() * 1000))
            t_090001 = int(round(day0.replace(hour=9, minute=0, second=1).timestamp() * 1000))
            plan["scheduled_items"].extend([
                (t_085601, 40, "PlaceOrder", {"account_id": "DESK", "client_order_id": "cls-desk-fba-1", "instrument_id": fast_id, "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 80, "qty_lots": 3}, "cls:fba:desk"),
                (t_085601 + 1, 40, "PlaceOrder", {"account_id": "DEMO", "client_order_id": "cls-demo-fba-1", "instrument_id": fast_id, "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 95, "qty_lots": 3}, "cls:fba:demo"),
                (t_090001, 40, "PlaceOrder", {"account_id": "DESK", "client_order_id": "cls-desk-clob-fast", "instrument_id": fast_id, "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 88, "qty_lots": 20}, "cls:clob:desk-fast"),
            ])
            if pro_id != fast_id:
                plan["scheduled_items"].append(
                    (t_090001 + 1, 40, "PlaceOrder", {"account_id": "DESK", "client_order_id": "cls-desk-clob-pro", "instrument_id": pro_id, "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 360, "qty_lots": 10}, "cls:clob:desk-pro")
                )
        else:
            plan["default_demo_account"] = "H00"

        # Pre-generate deterministic daily schedule (08:56 FBA wakeups, MM 15-min wakeups, and daily jobs!)
        cur_dt = datetime.fromtimestamp(cfg.start_ms / 1000.0, tz=tz).replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = datetime.fromtimestamp(cfg.expiry_ms / 1000.0, tz=tz)
        day_idx = 0
        while cur_dt < end_dt:
            if days_override is not None and day_idx >= days_override:
                break
            day_tag = cur_dt.strftime("%Y%m%d")
            # 08:56 daily pre-buy / inventory strategy wakeup (§8.2)
            t_0856 = int(round(cur_dt.replace(hour=8, minute=56, second=0).timestamp() * 1000))
            if cfg.start_ms <= t_0856 < cfg.expiry_ms:
                plan["scheduled_items"].append(
                    (t_0856, 50, "StrategyWakeup", {"kind": "DAILY_PREBUY", "day_index": day_idx}, f"strat:prebuy:{day_tag}")
                )
            # 09:01 CLOB strategy refresh wakeup
            t_0901 = int(round(cur_dt.replace(hour=9, minute=1, second=0).timestamp() * 1000))
            if cfg.start_ms <= t_0901 < cfg.expiry_ms:
                plan["scheduled_items"].append(
                    (t_0901, 50, "StrategyWakeup", {"kind": "CLOB_OPEN", "day_index": day_idx}, f"strat:clob:{day_tag}")
                )
            # MM wakeups every 15 min from 09:05 to 21:00 (+ near expiry last hour!)
            for mm_idx, mm_id in enumerate(sorted(aid for aid, meta in plan["participants"].items() if meta["kind"] == "M")):
                offset_ms = (mm_idx + 1) * 1000  # distinct wakeup offsets per §8.4
                m_dt = cur_dt.replace(hour=9, minute=5, second=0)
                stop_dt = cur_dt.replace(hour=21, minute=5, second=0)
                slot = 0
                while m_dt < stop_dt:
                    m_ms = int(round(m_dt.timestamp() * 1000)) + offset_ms
                    if cfg.start_ms <= m_ms < cfg.expiry_ms:
                        plan["scheduled_items"].append(
                            (m_ms, 50, "MMWakeup", {"account_id": mm_id, "day_index": day_idx}, f"mm:{mm_id}:{day_tag}:{slot}")
                        )
                    slot += 1
                    m_dt += timedelta(minutes=15)

            # Background consumer demand jobs (09:05..21:00) per §8.1
            for aid in sorted(plan["participants"].keys()):
                meta = plan["participants"][aid]
                if meta["kind"] == "M":
                    continue
                n_jobs = det_randint(cfg.seed, aid, day_idx, -1, "daily_jobs", meta["daily_lo"], meta["daily_hi"])
                for j in range(n_jobs):
                    minute_off = det_randint(cfg.seed, aid, day_idx, j, "start_min", 0, (21 - 9) * 60 - 5)
                    arr_dt = cur_dt.replace(hour=9, minute=5, second=0) + timedelta(minutes=minute_off)
                    arr_ms = int(round(arr_dt.timestamp() * 1000))
                    if meta["kind"] == "H":
                        wait_ms = 10 * 60_000
                    elif meta["kind"] == "B":
                        wait_ms = 6 * 3_600_000
                    else:
                        wait_ms = 30 * 60_000
                    dl_ms = min(arr_ms + wait_ms, cfg.expiry_ms - 1000)
                    if arr_ms >= dl_ms:
                        continue
                    plan["scheduled_items"].append(
                        (
                            arr_ms,
                            50,
                            "BgJobArrive",
                            {
                                "account_id": aid,
                                "kind": meta["kind"],
                                "primary_instrument": meta["primary_instrument"],
                                "day_index": day_idx,
                                "job_index": j,
                                "deadline_ms": dl_ms,
                                "demand_ic": 1000,
                            },
                            f"job:{aid}:{day_tag}:{j}",
                        )
                    )

            # End-of-day forecast update at 23:55
            t_eod = int(round(cur_dt.replace(hour=23, minute=55, second=0).timestamp() * 1000))
            if cfg.start_ms <= t_eod < cfg.expiry_ms:
                plan["scheduled_items"].append(
                    (t_eod, 50, "DayRollover", {"day_index": day_idx}, f"eod:{day_tag}")
                )

            cur_dt += timedelta(days=1)
            day_idx += 1

        # Near-expiry last-hour MM unwind checks (T-55m, T-30m, T-10m, T-5m)
        for mm_idx, mm_id in enumerate(sorted(aid for aid, meta in plan["participants"].items() if meta["kind"] == "M")):
            for mins_before in (55, 30, 10, 5):
                t_mm = cfg.expiry_ms - mins_before * 60_000 + (mm_idx + 1) * 500
                if cfg.start_ms <= t_mm < cfg.expiry_ms:
                    plan["scheduled_items"].append(
                        (t_mm, 50, "MMWakeup", {"account_id": mm_id, "day_index": 30}, f"mm:exp:{mm_id}:{mins_before}")
                    )

        plan["enable_strategies"] = True
        return plan

    return plan
