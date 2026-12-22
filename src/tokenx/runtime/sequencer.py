"""Single-writer RunRuntime: C++20 Engine + SQLite WAL + Virtual Clock + Strategies + Task Executor."""
from __future__ import annotations

import fcntl
import json
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from tokenx import _core
from tokenx.adapters.openrouter import (
    OpenRouterNormalizer,
    TpiCalculator,
    load_offline_openrouter_fixture,
)
from tokenx.adapters.provider import MockProvider, OpenAICompatibleProvider, ProviderDisabledError
from tokenx.config import ResolvedConfig, canonical_json, sha256_hex
from tokenx.data.projections import MarketProjection
from tokenx.execution.meter import EndpointSpec, RateTracker, compute_worst_case_ic
from tokenx.execution.planner import ManagedTask, TaskExecutionManager
from tokenx.execution.router import SmartRouter
from tokenx.runtime.clock import (
    EventQueue,
    PRIO_EXPIRY,
    PRIO_ORDER,
    PRIO_PHASE,
    PRIO_PROVIDER_RESULT,
    PRIO_QUOTE_SHOCK,
    PRIO_TASK_DEADLINE,
    PRIO_WORKLOAD_STRATEGY,
    build_market_calendar,
)
from tokenx.runtime.replay import recover_engine_from_journal
from tokenx.runtime.live import LiveExecution
from tokenx.simulation.rng import det_reaction_delay_ms
from tokenx.simulation.shocks import ShockManager
from tokenx.simulation.workload import build_scenario_plan, load_workload_items
from tokenx.storage.journal import EventJournal, IdempotencyConflict, JournalWriteError
from tokenx.strategies.agents import ConsumerStrategy, MarketMakerStrategy
from tokenx.strategies.base import Intent, Level, View


class RunRuntime:
    """Owns one writable market run under strict single-writer serialization."""

    def __init__(
        self,
        run_id: str,
        cfg: ResolvedConfig,
        run_dir: Path,
        mode: str = "SIM",
        fault_hook: Optional[Callable[[str], None]] = None,
        days_override: Optional[int] = None,
        skip_init: bool = False,
        live_provider: Optional[OpenAICompatibleProvider] = None,
        autonomous: bool = False,
    ):
        self.run_id = run_id
        self.cfg = cfg
        self.mode = mode
        self.run_dir = Path(run_dir)
        self._lock = threading.RLock()
        self.live = None
        self._writer_file = None
        if cfg.scenario == "paper_live" or live_provider is not None:
            if (mode != "PAPER" or cfg.scenario != "paper_live" or not cfg.sources.get("live_enabled")
                    or not live_provider or not live_provider.enabled or live_provider.mode != "PAPER"
                    or cfg.market_mode != "CLOB_ONLY"
                    or (cfg.raw.get("competition", {}).get("profile") == "market-demo") != live_provider.simulated):
                raise ProviderDisabledError("LIVE_DISABLED")
            self.run_dir.mkdir(parents=True, exist_ok=True)
            self._writer_file = (self.run_dir / "writer.lock").open("a")
            try:
                fcntl.flock(self._writer_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._writer_file.close()
                raise RuntimeError("PAPER run already has a writer") from None

        self.engine = _core.Engine()
        self.journal = EventJournal(self.run_dir, fault_hook=fault_hook)
        self.projection = MarketProjection(run_id, tz_name=cfg.timezone)
        self.queue = EventQueue(cfg.start_ms)

        self.paused = True
        self.stopped = False
        self.speed: Any = 60.0  # float multiplier or "max"
        self._cmd_seq = 0
        self._wakeup_counts: Dict[str, int] = {}
        self._intent_seq = 0
        self._task_seq = 0
        self._pending_commands: Dict[str, Dict[str, Any]] = {}  # command_id -> pending status
        self._pending_by_key: Dict[Tuple[str, str], str] = {}  # (actor_id, idem_key) -> command_id
        self._subscribers: List[Callable[[List[Dict[str, Any]]], None]] = []

        # Execution & Simulation subsystems
        self.plan = build_scenario_plan(cfg, days_override=days_override)
        self.endpoints: Dict[str, EndpointSpec] = dict(self.plan["endpoints"])
        base_refs = {i.id: i.ref_ticks for i in cfg.instruments}
        self.shock_manager = ShockManager(base_refs, self.endpoints)
        self.rate_tracker = RateTracker(
            default_rpm=cfg.rate["rpm"],
            default_tpm=cfg.rate["tpm"],
            default_inflight=cfg.rate["max_inflight"],
        )
        self.mock_provider = MockProvider()
        self.provider = live_provider or self.mock_provider
        self.router = SmartRouter(lot_ic=cfg.lot_ic, tick_size_u=cfg.tick_size_u)
        self.task_mgr = TaskExecutionManager(
            router=self.router,
            rate_tracker=self.rate_tracker,
            provider=self.provider,
            lot_ic=cfg.lot_ic,
            tick_size_u=cfg.tick_size_u,
        )

        # Strategies
        self.mm_strategies: Dict[str, MarketMakerStrategy] = {}
        self.consumer_strategies: Dict[str, ConsumerStrategy] = {}
        self.all_strategies: Dict[str, Any] = {}
        if self.plan.get("enable_strategies"):
            for aid, meta in sorted(self.plan["participants"].items()):
                if meta["kind"] == "M":
                    st = MarketMakerStrategy(aid, meta["primary_instrument"])
                    self.mm_strategies[aid] = st
                    self.all_strategies[st.strategy_id] = st
                else:
                    st = ConsumerStrategy(aid, meta["kind"], meta["primary_instrument"], meta["daily_mean"])
                    self.consumer_strategies[aid] = st
                    self.all_strategies[st.strategy_id] = st

        # Offline P1 OpenRouter/TPI projection seed
        if live_provider is None:
            self._seed_offline_tpi()

        # Background playback thread
        self._thread: Optional[threading.Thread] = None
        self._wake_event = threading.Event()
        self._events_processed = 0
        self._start_wall = time.monotonic()

        if live_provider:
            self.live = LiveExecution(self, live_provider, autonomous)
            self.speed = 1
            existing = self.journal.get_run(run_id)
            if existing and existing["manifest"]["config_digest"] != cfg.digest:
                self.journal.close()
                self._writer_file.close()
                raise ValueError("PAPER journal configuration mismatch")
            if existing:
                self._restore_paper()
            else:
                self._bootstrap_new_run()
            self.start_background_loop()
        elif not skip_init:
            self._bootstrap_new_run()

    def _restore_paper(self):
        self.engine, _ = recover_engine_from_journal(self.journal, self.run_id)
        self._cmd_seq = self.engine.last_cmd_seq()
        self._seed_instruments()
        self.projection.apply_events(self.journal.load_events(self.run_id))
        self.queue.now_ms = max(self.queue.now_ms, self.projection.last_ts_ms)
        for cal in build_market_calendar(self.cfg):
            if self.projection.instruments[cal["payload"]["instrument_id"]]["status"] != "EXPIRED":
                self.queue.schedule(cal["ts_ms"], cal["priority"], cal["kind"], cal["payload"], timer_id=cal["timer_id"])
        self.sync_paper_clock()
        self.live.recover()
        self.journal.update_run_status(self.run_id, "ACTIVE")

    def sync_paper_clock(self):
        """Under the writer lock, expire contracts before processing orders or receipts."""
        if self.live:
            now = max(self.queue.now_ms, time.time_ns() // 1_000_000)
            while self.queue.peek() and self.queue.peek().ts_ms <= now:
                self.step_one()
            self.queue.now_ms = now

    def _seed_offline_tpi(self) -> None:
        try:
            fx_data = load_offline_openrouter_fixture()
            norm = OpenRouterNormalizer(source_kind="fixture")
            fx_val = Decimal(str(fx_data["metadata"].get("fx_virtual_yuan_per_usd", 7)))
            calc = TpiCalculator("tpi-v1", ["acme/fast-v1", "acme/pro-v1"], fx_virtual_yuan_per_usd=fx_val)
            for idx, batch in enumerate(fx_data.get("batches", [])):
                res = norm.ingest_batch(batch)
                obs_ms = res["observed_at_ms"]
                if idx == 0:
                    calc.set_base_from_quotes(obs_ms, norm.all_quotes())
                idx_snap = calc.compute_all_indices(obs_ms, norm.all_quotes())
                idx_snap["batch_id"] = batch["batch_id"]
                idx_snap["source_kind"] = "fixture"
                self.projection.record_index_snapshot(idx_snap)
                for q in res["quotes"]:
                    self.projection.record_quote_snapshot(q.to_dict(asof_ms=obs_ms))
        except Exception:
            pass

    def _seed_instruments(self):
        self.projection.seed_instruments([
            {"id": i.id, "model": i.model, "start_ms": self.cfg.start_ms, "expiry_ms": self.cfg.expiry_ms,
             "ref_ticks": i.ref_ticks, "status": "ACTIVE", "quality_code_bps": i.quality_code_bps,
             "phase": "FBA" if self.cfg.market_mode == "FBA_ONLY" else "CLOB"}
            for i in self.cfg.instruments
        ])

    def _bootstrap_new_run(self) -> None:
        manifest = {
            "schema_version": 1,
            "run_id": self.run_id,
            "mode": self.mode,
            "scenario": self.cfg.scenario,
            "seed": self.cfg.seed,
            "market_mode": self.cfg.market_mode,
            "timezone": self.cfg.timezone,
            "meter_version": "meter-v1",
            "config_digest": self.cfg.digest,
            "config": self.cfg.to_dict(),
            "default_demo_account": self.plan.get("default_demo_account"),
            "created_at_wall_ms": int(time.time() * 1000),
        }
        self.journal.create_run(self.run_id, manifest, status="ACTIVE")

        # 1. InitRun command
        inst_defs = [
            {
                "id": i.id,
                "model": i.model,
                "start_ms": self.cfg.start_ms,
                "expiry_ms": self.cfg.expiry_ms,
                "lot_ic": self.cfg.lot_ic,
                "tick_size_u": self.cfg.tick_size_u,
                "ref_ticks": i.ref_ticks,
                "quality_code_bps": i.quality_code_bps,
            }
            for i in self.cfg.instruments
        ]
        self._seed_instruments()
        self.sync_paper_clock()

        r_init = self.apply_command(
            kind="InitRun",
            payload={
                "market_mode": self.cfg.market_mode,
                "lot_ic": self.cfg.lot_ic,
                "tick_size_u": self.cfg.tick_size_u,
                "fee_bps": self.cfg.fee_bps,
                "risk": self.cfg.risk,
                "instruments": inst_defs,
            },
            actor_id="system",
            actor_role="internal",
            ts_ms=self.queue.now_ms,
            idem_key="init:run",
        )
        if not r_init["accepted"]:
            raise RuntimeError(f"InitRun failed: {r_init}")

        # 2. Issue initial endowments (accounts + cash + IC)
        for idx, endow in enumerate(self.plan["endowments"]):
            r_eq = self.apply_command(
                kind="IssueQuota",
                payload=endow,
                actor_id="system",
                actor_role="internal",
                ts_ms=self.queue.now_ms,
                idem_key=f"init:quota:{idx}:{endow['account_id']}:{endow.get('instrument_id', '')}",
            )
            if not r_eq["accepted"]:
                raise RuntimeError(f"IssueQuota failed: {r_eq}")

        # 3. Register strategies in projection
        for sid, st in sorted(self.all_strategies.items()):
            self.projection.strategies[sid] = {
                "strategy_id": sid,
                "account_id": st.account_id,
                "enabled": st.enabled,
                "kind": getattr(st, "kind", "M"),
                "instrument_id": st.instrument_id,
                "version": 1,
            }

        # 4. Schedule market calendar & scenario items
        for cal in build_market_calendar(self.cfg):
            self.queue.schedule(
                cal["ts_ms"], cal["priority"], cal["kind"], cal["payload"], timer_id=cal["timer_id"]
            )
        for ts_ms, prio, kind, payload, tid in self.plan["scheduled_items"]:
            self.queue.schedule(ts_ms, prio, kind, payload, timer_id=tid)

        if self.live:
            self.live.list_offers()
        # Save initial genesis snapshot
        self.take_snapshot()

        # If scenario specifies pause_at (e.g. classroom at 08:54:00), fast-forward to pause_at and pause!
        if self.cfg.pause_at_ms is not None and self.cfg.pause_at_ms > self.cfg.start_ms:
            self.seek_forward(self.cfg.pause_at_ms)
            self.paused = True
            self.take_snapshot()

    # --- Subscription & Broadcast ---

    def add_subscriber(self, cb: Callable[[List[Dict[str, Any]]], None]) -> None:
        with self._lock:
            self._subscribers.append(cb)

    def remove_subscriber(self, cb: Callable[[List[Dict[str, Any]]], None]) -> None:
        with self._lock:
            if cb in self._subscribers:
                self._subscribers.remove(cb)

    def _broadcast(self, events: List[Dict[str, Any]]) -> None:
        if not events:
            return
        with self._lock:
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(events)
            except Exception:
                pass

    # --- Core Single-Writer Command Execution ---

    def _compute_fingerprint(self, kind: str, actor_id: str, payload: Dict[str, Any]) -> str:
        return sha256_hex(canonical_json({"v": 1, "kind": kind, "actor_id": actor_id, "payload": payload}).encode("utf-8"))

    def apply_command(
        self,
        kind: str,
        payload: Dict[str, Any],
        actor_id: str,
        actor_role: str,
        ts_ms: Optional[int] = None,
        idem_key: Optional[str] = None,
        fingerprint: Optional[str] = None,
        outbox_ops: Optional[List[Dict[str, Any]]] = None,
        timer_ops: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Single-writer atomic apply -> WAL commit -> projection update -> broadcast."""
        with self._lock:
            if self.engine.is_halted_fatal():
                return {
                    "accepted": False,
                    "code": "ENGINE_HALTED",
                    "message": "Engine halted due to invariant failure.",
                    "command_id": None,
                    "last_seq": self.engine.last_seq(),
                    "events": [],
                }

            eff_ts = int(ts_ms) if ts_ms is not None else self.queue.now_ms
            fp = fingerprint or self._compute_fingerprint(kind, actor_id, payload)
            key = idem_key or f"auto:{self._cmd_seq + 1}:{kind}"

            # 1. Persistent idempotency lookup BEFORE mutating engine!
            existing = self.journal.lookup_idempotency(self.run_id, actor_id, key)
            if existing is not None:
                if existing["fingerprint"] != fp:
                    raise IdempotencyConflict(
                        f"Idempotency-Key '{key}' already used with a different request payload."
                    )
                return existing["reply"]

            # 2. Execute in C++20 core
            next_cmd_seq = self._cmd_seq + 1
            command_id = f"cmd-{next_cmd_seq}"
            env = {
                "cmd_seq": next_cmd_seq,
                "ts_ms": eff_ts,
                "run_id": self.run_id,
                "command_id": command_id,
                "actor_id": actor_id,
                "actor_role": actor_role,
                "kind": kind,
                "payload": payload,
            }

            t0 = time.monotonic()
            res = self.engine.apply(env)

            parsed_events = []
            for ev in res["events"]:
                parsed_events.append({
                    "v": ev["v"],
                    "seq": ev["seq"],
                    "cmd_seq": ev["cmd_seq"],
                    "ts_ms": ev["ts_ms"],
                    "kind": ev["kind"],
                    "payload_json": ev["payload_json"],
                    "payload": json.loads(ev["payload_json"]),
                })

            reply = {
                "run_id": self.run_id,
                "command_id": command_id,
                "cmd_seq": next_cmd_seq,
                "accepted": bool(res["accepted"]),
                "code": res["code"],
                "message": res["message"],
                "details": json.loads(res["details_json"]) if res.get("details_json") else {},
                "result": json.loads(res["result_json"]) if res.get("result_json") else {},
                "last_seq": self.engine.last_seq(),
            }

            # 3. Build automatic outbox ops for reservation commands
            auto_outbox = list(outbox_ops or [])
            if res["accepted"]:
                if kind == "ReserveCall":
                    auto_outbox.append({
                        "op": "upsert",
                        "reservation_id": payload["reservation_id"],
                        "state": "PENDING",
                        "request_ref": canonical_json({"endpoint_id": payload.get("endpoint_id"), "task_id": payload.get("task_id"), "item_id": payload.get("item_id")}),
                    })
                elif kind == "MarkDispatched":
                    auto_outbox.append({"op": "update_state", "reservation_id": payload["reservation_id"], "state": "SENDING"})
                elif kind in ("SettleCall", "ReconcileCall"):
                    auto_outbox.append({"op": "update_state", "reservation_id": payload["reservation_id"], "state": "SETTLED"})
                elif kind == "FailCall":
                    st = "RECONCILE" if (payload.get("unknown_outcome") or not payload.get("not_executed", True)) else "RELEASED"
                    auto_outbox.append({"op": "update_state", "reservation_id": payload["reservation_id"], "state": st})

            # OVER_USAGE is a business rejection that still transitions the core reservation.
            if res["code"] == "OVER_USAGE_RECONCILE":
                auto_outbox.append({"op": "update_state", "reservation_id": payload["reservation_id"], "state": "RECONCILE"})
            if kind in ("ExpireInstrument", "StopTask"):
                auto_outbox.extend({"op": "update_state", "reservation_id": e["payload"]["reservation_id"],
                                    "state": "RELEASED"} for e in parsed_events if e["kind"] == "CallReleased")

            # 4. Atomic SQLite WAL transaction commit (with rollback & engine recovery on failure per §4.3 & T16!)
            try:
                self.journal.commit_command(
                    run_id=self.run_id,
                    cmd_seq=next_cmd_seq,
                    command_id=command_id,
                    ts_ms=eff_ts,
                    actor_id=actor_id,
                    idem_key=key,
                    fingerprint=fp,
                    envelope=env,
                    reply=reply,
                    events=parsed_events,
                    outbox_ops=auto_outbox,
                    timer_ops=timer_ops,
                )
            except JournalWriteError:
                # Isolate & recover in-memory engine back to last committed journal point!
                recovered_eng, _ = recover_engine_from_journal(self.journal, self.run_id)
                self.engine = recovered_eng
                self._cmd_seq = self.engine.last_cmd_seq()
                raise

            commit_ms = (time.monotonic() - t0) * 1000.0
            self._cmd_seq = next_cmd_seq
            self._events_processed += len(parsed_events)
            self.projection.record_commit_latency_ms(commit_ms)

            # 5. Update immutable read projection AFTER disk commit
            self.projection.apply_events(parsed_events)
            self._refresh_fba_indicative(kind, payload)

            # 6. Periodic snapshot
            snap_every = int(self.cfg.storage.get("snapshot_every_commands", 10000))
            if snap_every > 0 and (self._cmd_seq % snap_every == 0):
                self.take_snapshot()

            # 7. Notify subscribers after commit
            self._broadcast(parsed_events)

            reply_with_ev = dict(reply)
            reply_with_ev["events"] = parsed_events
            return reply_with_ev

    def _refresh_fba_indicative(self, kind: str, payload: Dict[str, Any]) -> None:
        iid = payload.get("instrument_id")
        if not iid:
            return
        inst = self.projection.instruments.get(iid)
        if inst and inst.get("phase") == "FBA":
            b = json.loads(self.engine.book_snapshot_json(iid, 10))
            self.projection.set_indicative(iid, b.get("indicative"))

    def take_snapshot(self) -> Path:
        with self._lock:
            snap_str = self.engine.snapshot_json()
            dig = self.engine.state_digest()
            meta = {"now_ms": self.queue.now_ms, "paused": self.paused, "scenario": self.cfg.scenario}
            return self.journal.save_snapshot(
                self.run_id,
                self.engine.last_cmd_seq(),
                self.engine.last_seq(),
                snap_str,
                dig,
                version=1,
                runtime_meta=meta,
            )

    # --- External User Submission (supports QUEUED when paused per §10.1 & T15!) ---

    def submit_external_command(
        self,
        kind: str,
        payload: Dict[str, Any],
        actor_id: str,
        actor_role: str,
        idem_key: str,
        fingerprint: str,
        queue_if_paused: bool = False,
        extra_meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Submit user order/cancel/replace/task/shock; returns (http_status, body)."""
        with self._lock:
            self.sync_paper_clock()
            if self.live and kind not in ("PlaceOrder", "CancelOrder", "ReplaceOrder"):
                return 403, {"code": "LIVE_ACTION_DISABLED"}
            # 1. Check already committed idempotency
            existing = self.journal.lookup_idempotency(self.run_id, actor_id, idem_key)
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise IdempotencyConflict("Idempotency-Key reused with different request fingerprint.")
                rep = existing["reply"]
                return (200 if rep.get("accepted") else 422), rep

            # 2. Check in-flight queued idempotency (T15!)
            pk = (actor_id, idem_key)
            if pk in self._pending_by_key:
                cid = self._pending_by_key[pk]
                rec = self._pending_commands[cid]
                if rec["fingerprint"] != fingerprint:
                    raise IdempotencyConflict("Idempotency-Key reused with different request fingerprint while queued.")
                return 202, {
                    "run_id": self.run_id,
                    "command_id": cid,
                    "status": "QUEUED",
                    "poll_url": f"/api/v1/runs/{self.run_id}/commands/{cid}",
                }

            # 3. Queue if paused and requested (e.g. §4.2 / §10.1)
            if self.paused and queue_if_paused:
                max_pending = int(self.cfg.risk.get("max_pending_commands", 8192))
                if len(self._pending_commands) >= max_pending:
                    return 429, {
                        "command_id": None,
                        "code": "QUEUE_FULL",
                        "retryable": True,
                        "message": "Pending command queue is full.",
                        "details": {"max_pending_commands": max_pending},
                        "last_seq": self.engine.last_seq(),
                    }
                cid = f"qcmd-{len(self._pending_commands) + self._cmd_seq + 1}"
                self._pending_commands[cid] = {
                    "command_id": cid,
                    "status": "QUEUED",
                    "kind": kind,
                    "payload": payload,
                    "actor_id": actor_id,
                    "actor_role": actor_role,
                    "idem_key": idem_key,
                    "fingerprint": fingerprint,
                    "extra_meta": extra_meta or {},
                }
                self._pending_by_key[pk] = cid
                self.queue.schedule(
                    self.queue.now_ms,
                    PRIO_ORDER,
                    "QueuedExternalCommand",
                    {"queued_command_id": cid},
                    timer_id=f"qext:{cid}",
                )
                return 202, {
                    "run_id": self.run_id,
                    "command_id": cid,
                    "status": "QUEUED",
                    "poll_url": f"/api/v1/runs/{self.run_id}/commands/{cid}",
                }

            # 4. Execute immediately at current virtual clock
            if kind == "CreateTask":
                rep = self._submit_create_task(payload, actor_id, actor_role, idem_key, fingerprint, extra_meta or {})
            elif kind == "ApplyShock":
                rep = self._schedule_shock(payload, actor_id, actor_role, idem_key, fingerprint)
            else:
                rep = self.apply_command(
                    kind=kind,
                    payload=payload,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    ts_ms=self.queue.now_ms,
                    idem_key=idem_key,
                    fingerprint=fingerprint,
                )
                if rep.get("accepted") and kind in ("PlaceOrder", "CancelOrder", "ReplaceOrder"):
                    self._schedule_task_replan_soon()
            status = (201 if kind in ("PlaceOrder", "CreateTask", "ApplyShock") else 200) if rep.get("accepted") else 422
            return status, rep

    def get_command_status(self, command_id: Optional[str] = None, actor_id: Optional[str] = None,
                           idem_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            if idem_key is not None and actor_id is not None:
                pk = (actor_id, idem_key)
                if pk in self._pending_by_key:
                    cid = self._pending_by_key[pk]
                    return {"command_id": cid, "status": "QUEUED", "run_id": self.run_id}
                rec = self.journal.lookup_idempotency(self.run_id, actor_id, idem_key)
                if rec:
                    rep = rec["reply"]
                    return {
                        "command_id": rec["command_id"],
                        "status": "COMMITTED" if rep.get("accepted") else "REJECTED",
                        "reply": rep,
                    }
                return None
            if command_id is not None:
                if command_id in self._pending_commands:
                    return {"command_id": command_id, "status": "QUEUED", "run_id": self.run_id}
                rec = self.journal.get_command_by_id(self.run_id, command_id)
                if rec:
                    rep = rec["reply"]
                    return {
                        "command_id": rec["command_id"],
                        "status": "COMMITTED" if rep.get("accepted") else "REJECTED",
                        "reply": rep,
                    }
            return None

    # --- Task Submission & Execution ---

    def _submit_create_task(
        self,
        payload: Dict[str, Any],
        actor_id: str,
        actor_role: str,
        idem_key: str,
        fingerprint: str,
        extra_meta: Dict[str, Any],
    ) -> Dict[str, Any]:
        self._task_seq += 1
        task_id = payload.get("task_id") or f"tk-{self._task_seq:06d}"
        core_payload = dict(payload)
        core_payload["task_id"] = task_id
        # Strip planner-only fields before passing to C++ core
        workload_items = extra_meta.get("workload_items") or load_workload_items(core_payload.get("workload_id", "default"))
        session_id = core_payload.pop("session_id", None) or ""
        input_est = core_payload.pop("input_estimate", None)
        out_cap = core_payload.pop("output_cap", None)
        if input_est is not None or out_cap is not None:
            workload_items = [
                dict(it, input_tokens=input_est if input_est is not None else it["input_tokens"],
                     output_cap=out_cap if out_cap is not None else it["output_cap"],
                     output_tokens=out_cap if out_cap is not None else it["output_tokens"])
                for it in workload_items
            ]

        rep = self.apply_command(
            kind="CreateTask",
            payload=core_payload,
            actor_id=actor_id,
            actor_role=actor_role,
            ts_ms=self.queue.now_ms,
            idem_key=idem_key,
            fingerprint=fingerprint,
        )
        if rep.get("accepted"):
            reg_spec = dict(core_payload, session_id=session_id)
            self.task_mgr.register_task(
                reg_spec,
                workload_items,
                ts_ms=self.queue.now_ms,
                scripted_mode=bool(extra_meta.get("scripted_mode", False)),
            )
            # Schedule deadline handler at PRIO_TASK_DEADLINE (10) so it beats ClearAuction (11)!
            self.queue.schedule(
                int(core_payload["deadline_ms"]),
                PRIO_TASK_DEADLINE,
                "TaskDeadline",
                {"task_id": task_id, "account_id": core_payload["account_id"]},
                timer_id=f"tk:dl:{task_id}",
            )
            # Schedule planner run at next virtual ms
            self.queue.schedule(
                self.queue.now_ms + 1,
                PRIO_WORKLOAD_STRATEGY,
                "TaskPlanWakeup",
                {"task_id": task_id},
                timer_id=f"tk:plan:{task_id}:{self.queue.now_ms + 1}",
            )
        return rep

    def _schedule_task_replan_soon(self) -> None:
        if not self.task_mgr.active_tasks_sorted():
            return
        t = self.queue.now_ms + 1
        self.queue.schedule(t, PRIO_WORKLOAD_STRATEGY, "TaskPlanWakeup", {}, timer_id=f"tk:replan:{t}")

    def _run_task_planner(self) -> None:
        active = self.task_mgr.active_tasks_sorted()
        if not active:
            return
        earmarked_by_acct: Dict[str, Dict[str, int]] = {}
        instruments_by_id = {iid: dict(inst) for iid, inst in self.projection.instruments.items()}
        books_by_inst = {iid: self.projection.get_book(iid, depth=20) for iid in instruments_by_id}
        endpoints = list(self.shock_manager.effective_endpoints.values())

        for mt in active:
            core_task = json.loads(self.engine.task_json(mt.task_id))
            if not core_task or core_task.get("state") in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
                mt.state = core_task.get("state", mt.state)
                continue
            bal = json.loads(self.engine.account_balances_json(mt.account_id))
            open_children = [
                o for o in self.projection.orders.values()
                if o.get("task_id") == mt.task_id and o.get("status") in ("OPEN", "PARTIALLY_FILLED")
            ]
            ear = earmarked_by_acct.setdefault(mt.account_id, {})

            act = self.task_mgr.plan_actions_for_task(
                mt=mt,
                ts_ms=self.queue.now_ms,
                asof_seq=self.engine.last_seq(),
                core_task=core_task,
                account_balances=bal,
                instruments_by_id=instruments_by_id,
                books_by_inst=books_by_inst,
                open_child_orders=open_children,
                endpoints=endpoints,
                earmarked_ic=ear,
            )

            if act["finish_state"]:
                done_cnt = sum(1 for it in mt.items if it.state == "DONE")
                self.apply_command(
                    kind="StopTask",
                    payload={
                        "account_id": mt.account_id,
                        "task_id": mt.task_id,
                        "reason": "ALL_ITEMS_TERMINAL",
                        "target_state": act["finish_state"],
                        "completed_count": done_cnt,
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=self.queue.now_ms,
                    idem_key=f"tk:finish:{mt.task_id}:{self.queue.now_ms}",
                )
                mt.state = act["finish_state"]
                continue

            if act["decision"]:
                d = act["decision"]
                self.apply_command(
                    kind="RecordDecision",
                    payload={
                        "decision_id": d["decision_id"],
                        "strategy_id": d["strategy_id"],
                        "account_id": d["account_id"],
                        "observed_seq": d["observed_seq"],
                        "reason_code": d["reason_code"],
                        "features_json": canonical_json(d["features"]),
                        "intent_ids_json": canonical_json(d["intent_ids"]),
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=self.queue.now_ms,
                    idem_key=f"dec:{d['decision_id']}",
                )

            if act["plan_update"]:
                pu = act["plan_update"]
                self.apply_command(
                    kind="SetPlan",
                    payload={
                        "account_id": mt.account_id,
                        "task_id": mt.task_id,
                        "plan_version": pu["plan_version"],
                        "state": pu["state"],
                        "reason_code": pu["reason_code"],
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=self.queue.now_ms,
                    idem_key=f"plan:{mt.task_id}:v{pu['plan_version']}:{pu['state']}:{self._cmd_seq}",
                )

            for co in act["cancel_orders"]:
                self.apply_command(
                    kind="CancelOrder",
                    payload={"account_id": mt.account_id, "order_id": co["order_id"], "reason": co["reason"]},
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=self.queue.now_ms,
                    idem_key=f"tk:cxl:{co['order_id']}:{self._cmd_seq}",
                )
            if act["cancel_orders"]:
                self._schedule_task_replan_soon()

            for po in act["place_orders"]:
                p_clean = {k: v for k, v in po.items() if k != "order_reason"}
                self.apply_command(
                    kind="PlaceOrder",
                    payload=p_clean,
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=self.queue.now_ms,
                    idem_key=f"tk:ord:{p_clean['client_order_id']}",
                )

            for rc in act["reserve_calls"]:
                self._reserve_and_dispatch_call(mt, rc)

            # Schedule a gentle retry wakeup if items are still waiting and task not finished
            still_ready = any(it.state == "READY" for it in mt.items)
            if still_ready and mt.state not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
                retry_ts = min(mt.deadline_ms - 1, self.queue.now_ms + 30_000)
                if retry_ts > self.queue.now_ms:
                    self.queue.schedule(
                        retry_ts,
                        PRIO_WORKLOAD_STRATEGY,
                        "TaskPlanWakeup",
                        {"task_id": mt.task_id},
                        timer_id=f"tk:retry:{mt.task_id}:{retry_ts // 30000}",
                    )

    def _reserve_and_dispatch_call(self, mt: ManagedTask, rc: Dict[str, Any]) -> bool:
        it = rc["item"]
        ep: EndpointSpec = rc["endpoint"]
        rid = rc["reservation_id"]
        it.attempt += 1

        # 1. ReserveCall in C++20 core
        r_res = self.apply_command(
            kind="ReserveCall",
            payload={
                "reservation_id": rid,
                "account_id": mt.account_id,
                "task_id": mt.task_id,
                "item_id": it.item_id,
                "attempt": it.attempt,
                "source": rc["source"],
                "instrument_id": rc["instrument_id"],
                "endpoint_id": ep.endpoint_id,
                "quote_id": ep.quote_id,
                "reserved_ic": rc["reserved_ic"],
                "reserved_u": rc["reserved_u"],
                "input_upper": it.input_tokens,
                "output_cap": it.output_cap,
                "expires_at_ms": mt.deadline_ms,
            },
            actor_id="system",
            actor_role="internal",
            ts_ms=self.queue.now_ms,
            idem_key=f"res:{rid}",
        )
        if not r_res["accepted"]:
            return False

        it.state = "RESERVED"
        it.reservation_id = rid
        it.endpoint_id = ep.endpoint_id
        self.task_mgr.res_to_item[rid] = (mt.task_id, it.item_id)

        # 2. Acquire rate bucket & atomically MarkDispatched
        tokens = it.input_tokens + it.output_cap
        if not self.rate_tracker.acquire(rid, mt.account_id, ep, self.queue.now_ms, tokens):
            return False

        r_disp = self.apply_command(
            kind="MarkDispatched",
            payload={"reservation_id": rid, "endpoint_id": ep.endpoint_id},
            actor_id="system",
            actor_role="internal",
            ts_ms=self.queue.now_ms,
            idem_key=f"disp:{rid}",
        )
        if not r_disp["accepted"]:
            return False
        it.state = "DISPATCHED"

        # 3. Ask MockProvider to schedule deterministic virtual-clock receipt
        receipt = self.mock_provider.build_receipt(
            {
                "item": {
                    "input_tokens": it.input_tokens,
                    "cached_tokens": it.cached_tokens,
                    "output_cap": it.output_cap,
                    "output_tokens": it.output_tokens,
                    "latency_ms": it.latency_ms,
                    "pass_fast": it.pass_fast,
                    "pass_pro": it.pass_pro,
                },
                "attempt": it.attempt,
                "warm_cache": rc.get("warm_cache", False),
            },
            rid,
            ep,
        )
        arr_ms = self.queue.now_ms + max(1, int(receipt.get("latency_ms", ep.latency_ms)))
        self.queue.schedule(
            arr_ms,
            PRIO_PROVIDER_RESULT,
            "ProviderReceipt",
            {"reservation_id": rid, "account_id": mt.account_id, "endpoint_id": ep.endpoint_id, "receipt": receipt},
            timer_id=f"rcpt:{rid}:a{it.attempt}",
        )
        if receipt.get("duplicate"):
            self.queue.schedule(
                arr_ms + 50,
                PRIO_PROVIDER_RESULT,
                "ProviderReceipt",
                {"reservation_id": rid, "account_id": mt.account_id, "endpoint_id": ep.endpoint_id, "receipt": receipt},
                timer_id=f"rcpt-dup:{rid}:a{it.attempt}",
            )
        return True

    # --- Shock Scheduling & Execution ---

    def _schedule_shock(
        self,
        payload: Dict[str, Any],
        actor_id: str,
        actor_role: str,
        idem_key: str,
        fingerprint: str,
    ) -> Dict[str, Any]:
        eff_ms = int(payload.get("effective_ms") or 0)
        if eff_ms <= self.queue.now_ms:
            return self._execute_shock_start(payload, actor_id, actor_role, idem_key, fingerprint)
        # Future scheduled shock
        sid = payload["shock_id"]
        self.queue.schedule(
            eff_ms,
            PRIO_QUOTE_SHOCK,
            "ShockStart",
            {"payload": payload, "actor_id": actor_id, "actor_role": actor_role, "idem_key": idem_key, "fingerprint": fingerprint},
            timer_id=f"shock:start:{sid}",
        )
        return {
            "run_id": self.run_id,
            "command_id": f"sched-{sid}",
            "accepted": True,
            "code": "SCHEDULED",
            "result": {"shock_id": sid, "effective_ms": eff_ms, "status": "SCHEDULED"},
            "last_seq": self.engine.last_seq(),
        }

    def _execute_shock_start(
        self,
        payload: Dict[str, Any],
        actor_id: str,
        actor_role: str,
        idem_key: str,
        fingerprint: str,
    ) -> Dict[str, Any]:
        sid = payload["shock_id"]
        kind = payload["kind"]
        target = payload["target_id"]
        dur = payload.get("duration_ms")
        params = payload.get("params", {})

        rep = self.apply_command(
            kind="ApplyShock",
            payload={
                "shock_id": sid,
                "kind": kind,
                "target_id": target,
                "effective_ms": self.queue.now_ms,
                "duration_ms": dur,
                "params_json": canonical_json(params),
            },
            actor_id=actor_id,
            actor_role=actor_role,
            ts_ms=self.queue.now_ms,
            idem_key=idem_key,
            fingerprint=fingerprint,
        )
        if not rep["accepted"]:
            return rep

        # Recompute layered shock state & emit QuoteUpdated for changed refs (never fake trades!)
        eff = self.shock_manager.start_shock(sid, kind, target, params)
        self.endpoints = dict(self.shock_manager.effective_endpoints)
        for iid, new_ref in sorted(eff["changed_refs"].items()):
            self.apply_command(
                kind="ApplyQuote",
                payload={
                    "source": f"shock:{sid}",
                    "instrument_id": iid,
                    "ref_ticks": new_ref,
                    "quote_id": f"q-{sid}-{iid}",
                    "effective_ms": self.queue.now_ms,
                    "payload_json": canonical_json({"shock_id": sid, "kind": kind}),
                },
                actor_id="system",
                actor_role="internal",
                ts_ms=self.queue.now_ms,
                idem_key=f"quote:shock:{sid}:{iid}",
            )

        # Immediate shock actions for WHALE_SWEEP / DEADLINE_RUSH
        if kind == "WHALE_SWEEP":
            whale_acct = params.get("account_id") or ("H00" if "H00" in self.projection.accounts else self.plan.get("default_demo_account") or "DEMO")
            qty = min(int(params.get("qty_lots", 12)), self.cfg.risk["max_qty_lots"])
            ref = self.shock_manager.effective_ref_ticks.get(target, 100)
            prot = int(params.get("price_ticks", ref + max(5, ref // 10)))
            self.apply_command(
                kind="PlaceOrder",
                payload={
                    "account_id": whale_acct,
                    "client_order_id": f"whale-{sid}",
                    "instrument_id": target,
                    "side": "BUY",
                    "type": "LIMIT",
                    "tif": "IOC",
                    "post_only": False,
                    "price_ticks": prot,
                    "qty_lots": qty,
                },
                actor_id="system",
                actor_role="internal",
                ts_ms=self.queue.now_ms,
                idem_key=f"whale:ord:{sid}",
            )
        elif kind == "DEADLINE_RUSH":
            rush_count = int(params.get("jobs_per_h", 4))
            h_accts = sorted(aid for aid, m in self.plan.get("participants", {}).items() if m["kind"] == "H")[:8]
            for h_idx, aid in enumerate(h_accts):
                prim = self.plan["participants"][aid]["primary_instrument"]
                for k in range(rush_count):
                    t_arr = self.queue.now_ms + (h_idx * 4 + k + 1) * 5000
                    if t_arr < self.cfg.expiry_ms - 60_000:
                        self.queue.schedule(
                            t_arr,
                            PRIO_WORKLOAD_STRATEGY,
                            "BgJobArrive",
                            {
                                "account_id": aid,
                                "kind": "H",
                                "primary_instrument": prim,
                                "day_index": 99,
                                "job_index": h_idx * 10 + k,
                                "deadline_ms": min(t_arr + 600_000, self.cfg.expiry_ms - 1000),
                                "demand_ic": 1000,
                            },
                            timer_id=f"rush:{sid}:{aid}:{k}",
                        )

        # Trigger immediate MM revaluation & task replanning on price/endpoint shocks
        for mm_id in sorted(self.mm_strategies.keys()):
            self.queue.schedule(
                self.queue.now_ms + 5,
                PRIO_WORKLOAD_STRATEGY,
                "MMWakeup",
                {"account_id": mm_id, "shock_id": sid},
                timer_id=f"mm:shock:{sid}:{mm_id}",
            )
        self._schedule_task_replan_soon()

        # Schedule automatic EndShock if duration_ms provided
        if dur is not None and int(dur) > 0:
            end_ms = min(self.cfg.expiry_ms - 1, self.queue.now_ms + int(dur))
            if end_ms > self.queue.now_ms:
                self.queue.schedule(end_ms, PRIO_QUOTE_SHOCK, "ShockEnd", {"shock_id": sid}, timer_id=f"shock:end:{sid}")

        return rep

    # --- Strategy Execution ---

    def _build_view(self, account_id: str, instrument_id: str, exclude_own_from_book: bool = False) -> View:
        bal = json.loads(self.engine.account_balances_json(account_id))
        pos = (bal.get("positions") or {}).get(instrument_id, {})
        inst = self.projection.instruments.get(instrument_id, {})
        open_orders = [
            o for o in self.projection.orders.values()
            if o.get("account_id") == account_id
            and o.get("instrument_id") == instrument_id
            and o.get("status") in ("OPEN", "PARTIALLY_FILLED")
        ]
        open_orders.sort(key=lambda o: o.get("accepted_seq", 0))

        raw_book = self.projection.books.get(instrument_id, {"BUY": {}, "SELL": {}})
        bid_map = dict(raw_book["BUY"])
        ask_map = dict(raw_book["SELL"])
        if exclude_own_from_book:
            for o in open_orders:
                px = int(o["price_ticks"])
                lv = int(o["leaves_lots"])
                target_map = bid_map if o["side"] == "BUY" else ask_map
                if px in target_map:
                    target_map[px] -= lv
                    if target_map[px] <= 0:
                        target_map.pop(px, None)

        bids = tuple(Level(px, qty) for px, qty in sorted(bid_map.items(), reverse=True)[:10])
        asks = tuple(Level(px, qty) for px, qty in sorted(ask_map.items())[:10])
        return View(
            ts_ms=self.queue.now_ms,
            asof_seq=self.engine.last_seq(),
            account_id=account_id,
            instrument_id=instrument_id,
            phase=inst.get("phase", "CLOB"),
            expiry_ms=self.cfg.expiry_ms,
            cash_free_u=int(bal.get("cash_free_u", 0)),
            free_ic=int(pos.get("free_ic", 0)),
            order_ic=int(pos.get("order_ic", 0)),
            ref_ticks=inst.get("ref_ticks"),
            bids=bids,
            asks=asks,
            open_orders=tuple(open_orders),
            tick_size_u=self.cfg.tick_size_u,
            lot_ic=self.cfg.lot_ic,
        )

    def _run_strategy(self, st: Any, event: Dict[str, Any], exclude_own: bool = False) -> None:
        if not st.enabled:
            return
        try:
            view = self._build_view(st.account_id, st.instrument_id, exclude_own_from_book=exclude_own)
            intents = st.on_event(view, event)
        except Exception as exc:
            # Strategy exception isolates only this strategy instance & cancels its open orders (§4.5)
            st.enabled = False
            self.apply_command(
                kind="SetStrategy",
                payload={
                    "strategy_id": st.strategy_id,
                    "account_id": st.account_id,
                    "enabled": False,
                    "params_json": canonical_json({"error": str(exc)}),
                    "cancel_open_orders": True,
                },
                actor_id="system",
                actor_role="internal",
                ts_ms=self.queue.now_ms,
                idem_key=f"strat:err:{st.strategy_id}:{self._cmd_seq}",
            )
            return

        if not intents:
            return
        w_cnt = self._wakeup_counts.get(st.account_id, 0) + 1
        self._wakeup_counts[st.account_id] = w_cnt
        delay = det_reaction_delay_ms(self.cfg.seed, st.account_id, w_cnt)
        exec_ts = min(self.cfg.expiry_ms - 1, self.queue.now_ms + delay)
        if exec_ts <= self.queue.now_ms:
            return

        has_cancels = any(i.action == "CANCEL" for i in intents)
        intent_ids = []
        for idx, it in enumerate(intents):
            if it.action == "WAIT":
                continue
            self._intent_seq += 1
            iid = f"int-{self._intent_seq:07d}"
            intent_ids.append(iid)
            self.queue.schedule(
                exec_ts,
                PRIO_ORDER,
                "StrategyIntent",
                {
                    "intent_id": iid,
                    "strategy_id": st.strategy_id,
                    "account_id": st.account_id,
                    "instrument_id": st.instrument_id,
                    "action": it.action,
                    "order_id": it.order_id,
                    "side": it.side,
                    "price_ticks": it.price_ticks,
                    "qty_lots": it.qty_lots,
                    "tif": it.tif,
                    "post_only": it.post_only,
                    "reason_code": it.reason_code,
                    "observed_seq": it.observed_seq,
                },
                timer_id=f"sint:{iid}",
            )

        # Record decision audit for MM or when actionable intents emitted
        if intent_ids or isinstance(st, MarketMakerStrategy):
            dec_id = self.task_mgr.next_decision_id()
            self.apply_command(
                kind="RecordDecision",
                payload={
                    "decision_id": dec_id,
                    "strategy_id": st.strategy_id,
                    "account_id": st.account_id,
                    "observed_seq": view.asof_seq,
                    "reason_code": intents[0].reason_code,
                    "features_json": canonical_json(intents[0].features),
                    "intent_ids_json": canonical_json(intent_ids),
                },
                actor_id="system",
                actor_role="internal",
                ts_ms=self.queue.now_ms,
                idem_key=f"sdec:{dec_id}",
            )

        # If strategy cancelled old quotes first (e.g. MM or L), schedule POST_CANCEL requote right after cancel executes!
        if has_cancels and event.get("phase_step") != "POST_CANCEL":
            re_ts = min(self.cfg.expiry_ms - 1, exec_ts + 2)
            if re_ts > exec_ts:
                self.queue.schedule(
                    re_ts,
                    PRIO_WORKLOAD_STRATEGY,
                    "MMWakeup" if isinstance(st, MarketMakerStrategy) else "SingleStrategyWakeup",
                    {"account_id": st.account_id, "phase_step": "POST_CANCEL"},
                    timer_id=f"postcxl:{st.strategy_id}:{re_ts}",
                )

    # --- Event Queue Step Dispatcher ---

    def step_one(self) -> Optional[Dict[str, Any]]:
        """Execute exactly one scheduled item from the priority heap and all its atomic events."""
        with self._lock:
            item = self.queue.pop()
            if item is None:
                return None

            kind = item.kind
            p = item.payload
            ts = item.ts_ms
            tid = item.timer_id
            result: Optional[Dict[str, Any]] = None

            if kind in ("OpenAuction", "ClearAuction", "ExpireInstrument"):
                result = self.apply_command(
                    kind=kind,
                    payload=p,
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"cal:{tid}",
                )
                self._schedule_task_replan_soon()

            elif kind == "PlaceOrder":
                result = self.apply_command(
                    kind="PlaceOrder",
                    payload=p,
                    actor_id=p["account_id"],
                    actor_role="trader",
                    ts_ms=ts,
                    idem_key=f"sched:{tid}",
                )
                self._schedule_task_replan_soon()

            elif kind == "QueuedExternalCommand":
                qcid = p["queued_command_id"]
                rec = self._pending_commands.pop(qcid, None)
                if rec:
                    self._pending_by_key.pop((rec["actor_id"], rec["idem_key"]), None)
                    if rec["kind"] == "CreateTask":
                        result = self._submit_create_task(
                            rec["payload"], rec["actor_id"], rec["actor_role"],
                            rec["idem_key"], rec["fingerprint"], rec["extra_meta"]
                        )
                    elif rec["kind"] == "ApplyShock":
                        result = self._schedule_shock(
                            rec["payload"], rec["actor_id"], rec["actor_role"],
                            rec["idem_key"], rec["fingerprint"]
                        )
                    else:
                        result = self.apply_command(
                            kind=rec["kind"],
                            payload=rec["payload"],
                            actor_id=rec["actor_id"],
                            actor_role=rec["actor_role"],
                            ts_ms=ts,
                            idem_key=rec["idem_key"],
                            fingerprint=rec["fingerprint"],
                        )
                        self._schedule_task_replan_soon()

            elif kind == "ScriptedConsume":
                # Used by smoke_market (§8.6 step 4) to consume 1000 IC deterministically
                tk_id = p["task_id"]
                self.apply_command(
                    kind="CreateTask",
                    payload={
                        "task_id": tk_id,
                        "client_task_id": tk_id,
                        "account_id": p["account_id"],
                        "kind": "CODE_EVAL",
                        "workload_id": "smoke-std",
                        "target_count": 1,
                        "budget_u": 10000,
                        "deadline_ms": p["deadline_ms"],
                        "allowed_instruments": [p["instrument_id"]],
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"sm:tk:{tk_id}",
                )
                rid = f"res-{tk_id}-1"
                self.apply_command(
                    kind="ReserveCall",
                    payload={
                        "reservation_id": rid,
                        "account_id": p["account_id"],
                        "task_id": tk_id,
                        "item_id": "item-1",
                        "attempt": 1,
                        "source": "INTERNAL",
                        "instrument_id": p["instrument_id"],
                        "endpoint_id": p["endpoint_id"],
                        "quote_id": "q-smoke",
                        "reserved_ic": p["reserved_ic"],
                        "reserved_u": 0,
                        "input_upper": p["input_tokens"],
                        "output_cap": p["output_tokens"],
                        "expires_at_ms": p["deadline_ms"],
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"sm:res:{rid}",
                )
                self.apply_command(
                    kind="MarkDispatched",
                    payload={"reservation_id": rid, "endpoint_id": p["endpoint_id"]},
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"sm:disp:{rid}",
                )
                result = self.apply_command(
                    kind="SettleCall",
                    payload={
                        "reservation_id": rid,
                        "receipt_id": f"rcpt-{rid}",
                        "endpoint_id": p["endpoint_id"],
                        "attempt": 1,
                        "total_input": p["input_tokens"],
                        "cached_input": p["cached_tokens"],
                        "output_tokens": p["output_tokens"],
                        "actual_u": 0,
                        "is_late": False,
                        "passed": True,
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"sm:settle:{rid}",
                )
                self.apply_command(
                    kind="StopTask",
                    payload={
                        "account_id": p["account_id"],
                        "task_id": tk_id,
                        "reason": "COMPLETED",
                        "target_state": "COMPLETED",
                        "completed_count": 1,
                    },
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"sm:stop:{tk_id}",
                )

            elif kind == "TaskDeadline":
                tk_id = p["task_id"]
                mt = self.task_mgr.tasks.get(tk_id)
                core_t = json.loads(self.engine.task_json(tk_id))
                if core_t and core_t.get("state") not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
                    done_cnt = int(core_t.get("completed_count", 0))
                    target_cnt = int(core_t.get("target_count", 1))
                    if done_cnt >= target_cnt:
                        st_final = "COMPLETED"
                    elif done_cnt > 0:
                        st_final = "PARTIAL"
                    else:
                        st_final = "FAILED"
                    result = self.apply_command(
                        kind="StopTask",
                        payload={
                            "account_id": p["account_id"],
                            "task_id": tk_id,
                            "reason": "DEADLINE_REACHED",
                            "target_state": st_final,
                            "completed_count": done_cnt,
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"tk:dl:{tk_id}",
                    )
                    if mt:
                        mt.state = json.loads(self.engine.task_json(tk_id)).get("state", st_final)

            elif kind == "ProviderReceipt":
                rid = p["reservation_id"]
                rcpt = p["receipt"]
                self.rate_tracker.on_receipt(rid, p["account_id"], p["endpoint_id"])
                if rcpt.get("ok"):
                    result = self.apply_command(
                        kind="SettleCall",
                        payload={
                            "reservation_id": rid,
                            "receipt_id": rcpt["receipt_id"],
                            "endpoint_id": rcpt["endpoint_id"],
                            "attempt": rcpt["attempt"],
                            "total_input": rcpt["total_input"],
                            "cached_input": rcpt["cached_input"],
                            "output_tokens": rcpt["output_tokens"],
                            "actual_u": rcpt["actual_u"],
                            "is_late": False,
                            "passed": rcpt.get("passed", True),
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"rcpt:{tid}",
                    )
                    if result["accepted"]:
                        self.task_mgr.on_call_settled(rid, ts)
                    elif result["code"] == "OVER_USAGE_RECONCILE":
                        self.task_mgr.on_call_unknown(rid)
                else:
                    result = self.apply_command(
                        kind="FailCall",
                        payload={
                            "reservation_id": rid,
                            "receipt_id": rcpt["receipt_id"],
                            "not_executed": bool(rcpt.get("not_executed", True)),
                            "unknown_outcome": bool(rcpt.get("unknown_outcome", False)),
                            "reason": rcpt.get("reason", "PROVIDER_ERROR"),
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"fail:{tid}",
                    )
                    if rcpt.get("unknown_outcome") or not rcpt.get("not_executed", True):
                        self.task_mgr.on_call_unknown(rid)
                    else:
                        self.task_mgr.on_call_released(rid, can_retry=True)
                self._schedule_task_replan_soon()

            elif kind == "TaskPlanWakeup":
                self._run_task_planner()

            elif kind == "ShockStart":
                result = self._execute_shock_start(
                    p["payload"], p["actor_id"], p["actor_role"], p["idem_key"], p["fingerprint"]
                )

            elif kind == "ShockEnd":
                sid = p["shock_id"]
                result = self.apply_command(
                    kind="EndShock",
                    payload={"shock_id": sid, "effective_ms": ts},
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts,
                    idem_key=f"shock:end:{sid}",
                )
                eff = self.shock_manager.end_shock(sid)
                self.endpoints = dict(self.shock_manager.effective_endpoints)
                for iid, new_ref in sorted(eff["changed_refs"].items()):
                    self.apply_command(
                        kind="ApplyQuote",
                        payload={
                            "source": f"shock_end:{sid}",
                            "instrument_id": iid,
                            "ref_ticks": new_ref,
                            "quote_id": f"q-end-{sid}-{iid}",
                            "effective_ms": ts,
                            "payload_json": canonical_json({"shock_id": sid, "restored": True}),
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"quote:shock_end:{sid}:{iid}",
                    )
                self._schedule_task_replan_soon()

            elif kind == "StrategyWakeup":
                for aid in sorted(self.consumer_strategies.keys()):
                    self._run_strategy(self.consumer_strategies[aid], p, exclude_own=False)
                for aid in sorted(self.mm_strategies.keys()):
                    self._run_strategy(self.mm_strategies[aid], p, exclude_own=True)

            elif kind == "MMWakeup":
                st = self.mm_strategies.get(p["account_id"])
                if st:
                    self._run_strategy(st, p, exclude_own=True)

            elif kind == "SingleStrategyWakeup":
                st = self.consumer_strategies.get(p["account_id"])
                if st:
                    self._run_strategy(st, p, exclude_own=False)

            elif kind == "StrategyIntent":
                if p["action"] == "CANCEL" and p.get("order_id"):
                    result = self.apply_command(
                        kind="CancelOrder",
                        payload={"account_id": p["account_id"], "order_id": p["order_id"], "reason": p["reason_code"]},
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"sint:cxl:{p['intent_id']}",
                    )
                elif p["action"] == "PLACE":
                    result = self.apply_command(
                        kind="PlaceOrder",
                        payload={
                            "account_id": p["account_id"],
                            "client_order_id": p["intent_id"],
                            "instrument_id": p["instrument_id"],
                            "side": p["side"],
                            "type": "LIMIT",
                            "tif": p["tif"],
                            "post_only": bool(p.get("post_only", False)),
                            "price_ticks": int(p["price_ticks"]),
                            "qty_lots": int(p["qty_lots"]),
                            "decision_id": None,
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts,
                        idem_key=f"sint:plc:{p['intent_id']}",
                    )
                    self._schedule_task_replan_soon()

            elif kind == "BgJobArrive":
                self._handle_bg_job(p, ts)

            elif kind == "DayRollover":
                for st in self.consumer_strategies.values():
                    st.on_day_rollover()

            return {"kind": kind, "ts_ms": ts, "timer_id": tid, "result": result}

    def _handle_bg_job(self, p: Dict[str, Any], ts_ms: int) -> None:
        """Background consumer demand arrival: consume own IC if available, else buy 1 lot IOC in CLOB!"""
        aid = p["account_id"]
        iid = p["primary_instrument"]
        demand_ic = int(p.get("demand_ic", 1000))
        st = self.consumer_strategies.get(aid)
        if st:
            st.record_demand(demand_ic)

        inst = self.projection.instruments.get(iid, {})
        if inst.get("status") == "EXPIRED":
            return

        bal = json.loads(self.engine.account_balances_json(aid))
        pos = (bal.get("positions") or {}).get(iid, {})
        free_ic = int(pos.get("free_ic", 0))

        # If L developer is short on free_ic while holding an open SELL order, cancel its sell order first (§8.3)
        if free_ic < demand_ic and p["kind"] == "L":
            for o in list(self.projection.orders.values()):
                if o.get("account_id") == aid and o.get("instrument_id") == iid and o.get("side") == "SELL" and o.get("status") in ("OPEN", "PARTIALLY_FILLED"):
                    self.apply_command(
                        kind="CancelOrder",
                        payload={"account_id": aid, "order_id": o["order_id"], "reason": "L_SELF_DEMAND_RECALL"},
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts_ms,
                        idem_key=f"bg:recall:{o['order_id']}:{ts_ms}",
                    )
                    bal = json.loads(self.engine.account_balances_json(aid))
                    pos = (bal.get("positions") or {}).get(iid, {})
                    free_ic = int(pos.get("free_ic", 0))
                    break

        # If still short and in CLOB, try immediate IOC purchase up to ref price (or 75% for B, or alternate instrument for S)
        if free_ic < demand_ic and inst.get("phase") == "CLOB":
            target_iid = iid
            ref = inst.get("ref_ticks") or 100
            book = self.projection.get_book(target_iid, depth=5)
            asks = book.get("asks", [])
            cap_px = (ref * 75) // 100 if p["kind"] == "B" else ref
            # Substitutable S may pick cheaper healthy instrument if primary ask > ref
            if p["kind"] == "S" and (not asks or asks[0]["price_ticks"] > cap_px):
                for alt_id, alt_inst in sorted(self.projection.instruments.items()):
                    if alt_id != iid and alt_inst.get("phase") == "CLOB" and alt_inst.get("status") == "ACTIVE":
                        alt_book = self.projection.get_book(alt_id, depth=5)
                        alt_asks = alt_book.get("asks", [])
                        alt_ref = alt_inst.get("ref_ticks") or 400
                        if alt_asks and alt_asks[0]["price_ticks"] <= alt_ref:
                            target_iid = alt_id
                            asks = alt_asks
                            cap_px = alt_ref
                            break
            if asks and asks[0]["price_ticks"] <= cap_px:
                buy_px = min(cap_px, asks[0]["price_ticks"] + max(1, cap_px // 50))
                if int(bal.get("cash_free_u", 0)) >= buy_px * self.cfg.tick_size_u:
                    self.apply_command(
                        kind="PlaceOrder",
                        payload={
                            "account_id": aid,
                            "client_order_id": f"bg-{aid}-{p['day_index']}-{p['job_index']}",
                            "instrument_id": target_iid,
                            "side": "BUY",
                            "type": "LIMIT",
                            "tif": "IOC",
                            "post_only": False,
                            "price_ticks": buy_px,
                            "qty_lots": 1,
                        },
                        actor_id="system",
                        actor_role="internal",
                        ts_ms=ts_ms,
                        idem_key=f"bg:buy:{aid}:{p['day_index']}:{p['job_index']}",
                    )
                    iid = target_iid
                    bal = json.loads(self.engine.account_balances_json(aid))
                    pos = (bal.get("positions") or {}).get(iid, {})
                    free_ic = int(pos.get("free_ic", 0))

        # Consume 1000 IC via 3-phase internal call (500 uncached + 1000 cached + 100 output = 1000 IC exact!)
        if free_ic >= demand_ic:
            rid = f"bgres-{aid}-{p['day_index']}-{p['job_index']}"
            ep_id = f"internal:{iid}"
            r1 = self.apply_command(
                kind="ReserveCall",
                payload={
                    "reservation_id": rid,
                    "account_id": aid,
                    "task_id": "",
                    "item_id": rid,
                    "attempt": 1,
                    "source": "INTERNAL",
                    "instrument_id": iid,
                    "endpoint_id": ep_id,
                    "quote_id": "q-bg",
                    "reserved_ic": demand_ic,
                    "reserved_u": 0,
                    "input_upper": 1500,
                    "output_cap": 100,
                    "expires_at_ms": p["deadline_ms"],
                },
                actor_id="system",
                actor_role="internal",
                ts_ms=ts_ms,
                idem_key=f"bg:res:{rid}",
            )
            if r1["accepted"]:
                r2 = self.apply_command(
                    kind="MarkDispatched",
                    payload={"reservation_id": rid, "endpoint_id": ep_id},
                    actor_id="system",
                    actor_role="internal",
                    ts_ms=ts_ms,
                    idem_key=f"bg:disp:{rid}",
                )
                if r2["accepted"]:
                    self.queue.schedule(
                        min(ts_ms + 5000, self.cfg.expiry_ms + 1000),
                        PRIO_PROVIDER_RESULT,
                        "ProviderReceipt",
                        {
                            "reservation_id": rid,
                            "account_id": aid,
                            "endpoint_id": ep_id,
                            "receipt": {
                                "ok": True,
                                "receipt_id": f"rcpt-{rid}",
                                "endpoint_id": ep_id,
                                "attempt": 1,
                                "total_input": 1500,
                                "cached_input": 1000,
                                "output_tokens": 100,
                                "actual_u": 0,
                                "passed": True,
                            },
                        },
                        timer_id=f"bgrcpt:{rid}",
                    )

    # --- Clock Controls (§4.2) ---

    def seek_forward(self, target_ms: int) -> Dict[str, Any]:
        """Process EVERY scheduled event with ts_ms <= target_ms in strict priority order (never skipping trades!)."""
        steps = 0
        with self._lock:
            target = int(target_ms)
            if target < self.queue.now_ms:
                raise ValueError("seek_forward cannot move backwards; use REPLAY for historical positions.")
            while True:
                nxt = self.queue.peek()
                if nxt is None or nxt.ts_ms > target:
                    break
                self.step_one()
                steps += 1
            if target > self.queue.now_ms:
                self.queue.now_ms = target
        return self.get_state(extra={"steps_executed": steps})

    def run_until_expiry(self, drain_post_expiry_ms: int = 10_000) -> Dict[str, Any]:
        return self.seek_forward(self.cfg.expiry_ms + drain_post_expiry_ms)

    def start_background_loop(self) -> None:
        with self._lock:
            self.paused = False
            self.stopped = False
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name=f"tokenx-{self.run_id}", daemon=True)
                self._thread.start()
            self._wake_event.set()

    def pause(self) -> Dict[str, Any]:
        with self._lock:
            self.paused = True
            self._wake_event.set()
            return self.get_state()

    def resume(self) -> Dict[str, Any]:
        self.start_background_loop()
        return self.get_state()

    def set_speed(self, speed: Any) -> Dict[str, Any]:
        with self._lock:
            self.speed = speed
            self._wake_event.set()
            return self.get_state()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self.paused = True
            self.stopped = True
            self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self.live:
            self.live.shutdown()
        self.journal.update_run_status(self.run_id, "STOPPED")
        return self.get_state()

    def close(self) -> None:
        self.stop()
        self.journal.close()
        if self._writer_file:
            self._writer_file.close()

    def _loop(self) -> None:
        while not self.stopped:
            if self.live:
                with self._lock:
                    self.sync_paper_clock()
                    if self.live.competition:
                        self.live.competition.tick()
                self._wake_event.wait(timeout=0.25)
                self._wake_event.clear()
                continue
            if self.paused:
                self._wake_event.wait(timeout=0.1)
                self._wake_event.clear()
                continue

            with self._lock:
                nxt = self.queue.peek()
                if nxt is None:
                    self.paused = True
                    continue
                delta_v_ms = max(0, nxt.ts_ms - self.queue.now_ms)
                spd = self.speed

            if spd != "max" and delta_v_ms > 0:
                wait_sec = delta_v_ms / (float(spd) * 1000.0)
                if wait_sec > 0.002:
                    # Wait in small interruptible slices (max 50ms) so UI controls respond instantly!
                    deadline_wall = time.monotonic() + min(wait_sec, 2.0)
                    while not self.stopped and not self.paused:
                        rem_w = deadline_wall - time.monotonic()
                        if rem_w <= 0:
                            break
                        self._wake_event.wait(timeout=min(0.05, rem_w))
                        if self._wake_event.is_set():
                            self._wake_event.clear()
                            break
                    if self.paused or self.stopped:
                        continue
            self.step_one()

    def get_state(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            phases = {iid: inst.get("phase") for iid, inst in self.projection.instruments.items()}
            elapsed = max(0.001, time.monotonic() - self._start_wall)
            out = {
                "run_id": self.run_id,
                "scenario": self.cfg.scenario,
                "mode": self.mode,
                "market_mode": self.cfg.market_mode,
                "seed": self.cfg.seed,
                "ts_ms": self.queue.now_ms,
                "start_ms": self.cfg.start_ms,
                "expiry_ms": self.cfg.expiry_ms,
                "paused": self.paused,
                "stopped": self.stopped,
                "speed": self.speed,
                "phases": phases,
                "last_seq": self.engine.last_seq(),
                "last_cmd_seq": self.engine.last_cmd_seq(),
                "queue_depth": len(self.queue),
                "pending_external": len(self._pending_commands),
                "events_per_sec": round(self._events_processed / elapsed, 1),
                "default_demo_account": self.plan.get("default_demo_account"),
                "live_enabled": self.live is not None and not self.stopped,
                "market_profile": self.cfg.raw.get("competition", {}).get("profile"),
                "simulated_gateway": bool(self.live and self.live.provider.simulated),
                "quote_source": self.cfg.sources.get("quote", "fixture"),
                "inference_source": self.cfg.sources.get("inference", "mock"),
            }
            if extra:
                out.update(extra)
            return out
