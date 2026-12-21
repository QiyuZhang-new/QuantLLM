"""TokenX unified CLI: run, replay, check, export, serve, export-openapi (§11.4)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from tokenx.api.server import TokenXServer
from tokenx.config import ROOT_DIR, load_config
from tokenx.runtime.replay import recover_engine_from_journal, verify_replay
from tokenx.runtime.sequencer import RunRuntime
from tokenx.schemas.models import build_openapi_spec
from tokenx.storage.journal import EventJournal


def _default_storage() -> Path:
    return ROOT_DIR / "var" / "runs"


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(scenario=args.scenario, seed=args.seed, market_mode=args.market_mode)
    storage = Path(args.storage_dir) if args.storage_dir else _default_storage()
    run_id = args.run_id or f"{args.scenario}-s{args.seed}-{time.strftime('%Y%m%d%H%M%S')}"
    run_dir = storage / run_id
    rt = RunRuntime(run_id, cfg, run_dir, days_override=args.days)
    t0 = time.monotonic()
    if args.until_expiry or args.speed == "max":
        rt.run_until_expiry()
    elif args.seek_ms:
        rt.seek_forward(args.seek_ms)
    elapsed = time.monotonic() - t0
    audit = json.loads(rt.engine.audit_summary_json())
    metrics = rt.projection.get_metrics()
    rt.take_snapshot()
    print(json.dumps({
        "run_id": run_id,
        "scenario": cfg.scenario,
        "seed": cfg.seed,
        "market_mode": cfg.market_mode,
        "offline": not cfg.sources.get("live_enabled", False),
        "run_dir": str(run_dir),
        "elapsed_sec": round(elapsed, 3),
        "state_digest": audit["state_digest"],
        "invariants_ok": audit["ok"],
        "last_cmd_seq": audit["last_cmd_seq"],
        "last_seq": audit["last_seq"],
        "total_trades": metrics["total_trades"],
        "total_volume_lots": metrics["total_volume_lots"],
        "total_turnover_u": metrics["total_turnover_u"],
        "instruments": audit["instruments"],
    }, indent=2, ensure_ascii=False))
    rt.close()
    return 0 if audit["ok"] else 1


def cmd_replay(args: argparse.Namespace) -> int:
    storage = Path(args.storage_dir) if args.storage_dir else _default_storage()
    run_dir = storage / args.run_id
    if not (run_dir / "journal.sqlite").exists():
        print(f"Error: run '{args.run_id}' not found in {storage}", file=sys.stderr)
        return 1
    j = EventJournal(run_dir)
    diff = verify_replay(j, args.run_id)
    j.close()
    print(json.dumps({
        "run_id": diff.run_id,
        "ok": diff.ok,
        "commands_replayed": diff.commands_replayed,
        "events_verified": diff.events_verified,
        "final_digest": diff.final_digest,
        "first_mismatch_cmd_seq": diff.first_mismatch_cmd_seq,
    }, indent=2, ensure_ascii=False))
    return 0 if diff.ok else 1


def cmd_check(args: argparse.Namespace) -> int:
    storage = Path(args.storage_dir) if args.storage_dir else _default_storage()
    run_dir = storage / args.run_id
    if not (run_dir / "journal.sqlite").exists():
        print(f"Error: run '{args.run_id}' not found in {storage}", file=sys.stderr)
        return 1
    j = EventJournal(run_dir)
    eng, rec_info = recover_engine_from_journal(j, args.run_id)
    audit = json.loads(eng.audit_summary_json())
    j.close()
    print(json.dumps({"recovery": rec_info, "audit": audit}, indent=2, ensure_ascii=False))
    return 0 if audit["ok"] else 1


def cmd_export(args: argparse.Namespace) -> int:
    storage = Path(args.storage_dir) if args.storage_dir else _default_storage()
    run_dir = storage / args.run_id
    if not (run_dir / "journal.sqlite").exists():
        print(f"Error: run '{args.run_id}' not found in {storage}", file=sys.stderr)
        return 1
    j = EventJournal(run_dir)
    out = Path(args.out) if args.out else (run_dir / "exports" / f"{args.run_id}.events.jsonl")
    j.export_jsonl(args.run_id, out)
    j.close()
    print(f"Exported events JSONL to {out}")
    return 0


def cmd_export_openapi(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(build_openapi_spec(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Exported OpenAPI 3.1 contract to {out}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    storage = Path(args.storage_dir) if args.storage_dir else _default_storage()
    srv = TokenXServer(
        host=args.host,
        port=args.port,
        storage_root=storage,
        initial_scenario=args.scenario,
        seed=args.seed,
        days_override=args.days,
    )
    rt = srv.run_manager.active_run
    op_cred = srv.auth.get_credential_by_role("operator")
    tr_cred = srv.auth.get_credential_by_role("trader")
    ob_cred = srv.auth.get_credential_by_role("observer")

    print("=" * 72)
    print("TokenX Trading System Demo (Offline P0 Sandbox)")
    print("=" * 72)
    print(f"URL:            http://{args.host}:{srv.actual_port}/")
    print(f"Active Run ID:  {rt.run_id if rt else 'none'}")
    print(f"Scenario:       {args.scenario} (seed={args.seed}, paused={rt.paused if rt else None})")
    print(f"Data Mode:      OFFLINE (quotes=fixture, inference=mock, live_enabled=false)")
    print(f"Journal Dir:    {rt.run_dir if rt else storage}")
    print("-" * 72)
    print("Local Startup Credentials (private terminal only, not logged to disk):")
    print(f"  operator : {op_cred}")
    print(f"  trader   : {tr_cred}")
    print(f"  observer : {ob_cred}")
    print("=" * 72)
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down TokenX server cleanly...")
    finally:
        srv.stop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tokenx", description="TokenX Exchange & Quantitative Trading System CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run a deterministic simulation scenario")
    p_run.add_argument("--scenario", default="smoke_market")
    p_run.add_argument("--seed", type=int, default=42)
    p_run.add_argument("--market-mode", default=None)
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--storage-dir", default=None)
    p_run.add_argument("--until-expiry", action="store_true")
    p_run.add_argument("--speed", default=None)
    p_run.add_argument("--seek-ms", type=int, default=None)
    p_run.add_argument("--days", type=int, default=None)
    p_run.set_defaults(func=cmd_run)

    p_rep = sub.add_parser("replay", help="Replay a recorded run and verify bit-for-bit determinism")
    p_rep.add_argument("--run-id", required=True)
    p_rep.add_argument("--verify", action="store_true")
    p_rep.add_argument("--storage-dir", default=None)
    p_rep.set_defaults(func=cmd_replay)

    p_chk = sub.add_parser("check", help="Recover run from snapshot+WAL and verify accounting invariants")
    p_chk.add_argument("--run-id", required=True)
    p_chk.add_argument("--storage-dir", default=None)
    p_chk.set_defaults(func=cmd_check)

    p_exp = sub.add_parser("export", help="Export run events to JSONL")
    p_exp.add_argument("--run-id", required=True)
    p_exp.add_argument("--format", default="jsonl")
    p_exp.add_argument("--out", default=None)
    p_exp.add_argument("--storage-dir", default=None)
    p_exp.set_defaults(func=cmd_export)

    p_oa = sub.add_parser("export-openapi", help="Export OpenAPI 3.1 contract JSON")
    p_oa.add_argument("--out", default="docs/openapi.json")
    p_oa.set_defaults(func=cmd_export_openapi)

    p_srv = sub.add_parser("serve", help="Start offline HTTP/WS server and Web Trading Terminal")
    p_srv.add_argument("--scenario", default="classroom")
    p_srv.add_argument("--seed", type=int, default=42)
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.add_argument("--storage-dir", default=None)
    p_srv.add_argument("--days", type=int, default=None)
    p_srv.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
