"""Verification replay, snapshot+tail recovery, and read-only view replay (§11.3)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tokenx import _core
from tokenx.storage.journal import EventJournal


@dataclass
class ReplayDiff:
    ok: bool
    run_id: str
    commands_replayed: int
    events_verified: int
    final_digest: str
    first_mismatch_cmd_seq: Optional[int] = None
    expected: Optional[Any] = None
    actual: Optional[Any] = None
    context_commands: Optional[List[Dict[str, Any]]] = None


def verify_replay(journal: EventJournal, run_id: str, expected_digest: Optional[str] = None) -> ReplayDiff:
    """Re-execute every recorded command from genesis in a fresh C++20 Engine and compare every event & digest."""
    commands = journal.load_commands(run_id, after_cmd_seq=0)
    eng = _core.Engine()
    events_verified = 0

    for idx, rec in enumerate(commands):
        cmd_seq = rec["cmd_seq"]
        env = rec["envelope"]
        res = eng.apply(env)
        expected_events = journal.load_events_for_command(run_id, cmd_seq)
        actual_events = res["events"]

        if len(actual_events) != len(expected_events):
            ctx = commands[max(0, idx - 20): idx + 1]
            return ReplayDiff(
                ok=False,
                run_id=run_id,
                commands_replayed=idx + 1,
                events_verified=events_verified,
                final_digest=eng.state_digest(),
                first_mismatch_cmd_seq=cmd_seq,
                expected=expected_events,
                actual=actual_events,
                context_commands=ctx,
            )

        for exp_e, act_e in zip(expected_events, actual_events):
            if (
                exp_e["seq"] != act_e["seq"]
                or exp_e["kind"] != act_e["kind"]
                or exp_e["ts_ms"] != act_e["ts_ms"]
                or json.loads(exp_e["payload_json"]) != json.loads(act_e["payload_json"])
            ):
                ctx = commands[max(0, idx - 20): idx + 1]
                return ReplayDiff(
                    ok=False,
                    run_id=run_id,
                    commands_replayed=idx + 1,
                    events_verified=events_verified,
                    final_digest=eng.state_digest(),
                    first_mismatch_cmd_seq=cmd_seq,
                    expected=exp_e,
                    actual=act_e,
                    context_commands=ctx,
                )
            events_verified += 1

    final_digest = eng.state_digest()
    if expected_digest is not None and final_digest != expected_digest:
        return ReplayDiff(
            ok=False,
            run_id=run_id,
            commands_replayed=len(commands),
            events_verified=events_verified,
            final_digest=final_digest,
            first_mismatch_cmd_seq=commands[-1]["cmd_seq"] if commands else 0,
            expected=expected_digest,
            actual=final_digest,
        )

    return ReplayDiff(
        ok=True,
        run_id=run_id,
        commands_replayed=len(commands),
        events_verified=events_verified,
        final_digest=final_digest,
    )


def recover_engine_from_journal(journal: EventJournal, run_id: str) -> Tuple[_core.Engine, Dict[str, Any]]:
    """Recover C++20 Engine from latest valid snapshot (with automatic fallback on corruption) + tail log replay."""
    eng = _core.Engine()
    loaded_cmd_seq = 0
    used_snapshot: Optional[str] = None
    corrupted_snapshots: List[str] = []
    runtime_meta: Dict[str, Any] = {}

    for snap in journal.list_snapshots(run_id):
        snap_path = journal.run_dir / snap["path"]
        try:
            wrapper = json.loads(snap_path.read_text(encoding="utf-8"))
            if wrapper.get("version") != 1 or wrapper.get("run_id") != run_id:
                raise ValueError("Snapshot header version/run_id mismatch")
            core_snap = wrapper["core_snapshot"]
            candidate = _core.Engine()
            candidate.restore_json(core_snap)
            if candidate.state_digest() != snap["digest"]:
                raise ValueError("Snapshot digest mismatch")
            eng = candidate
            loaded_cmd_seq = int(snap["cmd_seq"])
            used_snapshot = snap["path"]
            runtime_meta = wrapper.get("runtime_meta", {})
            break
        except Exception:
            corrupted_snapshots.append(snap["path"])
            continue

    tail_commands = journal.load_commands(run_id, after_cmd_seq=loaded_cmd_seq)
    for rec in tail_commands:
        res = eng.apply(rec["envelope"])
        if res.get("fatal_invariant_failure"):
            raise RuntimeError(f"Fatal invariant error during recovery at cmd_seq={rec['cmd_seq']}: {res['message']}")

    return eng, {
        "used_snapshot": used_snapshot,
        "loaded_cmd_seq": loaded_cmd_seq,
        "tail_commands_replayed": len(tail_commands),
        "corrupted_snapshots": corrupted_snapshots,
        "state_digest": eng.state_digest(),
        "runtime_meta": runtime_meta,
    }
