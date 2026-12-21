"""SQLite WAL authoritative event journal matching §11.1 DDL and atomic commit semantics."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from tokenx.config import canonical_json, sha256_hex

DDL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  manifest_json TEXT NOT NULL,
  last_cmd_seq INTEGER NOT NULL DEFAULT 0,
  last_seq INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commands (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  cmd_seq INTEGER NOT NULL,
  command_id TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  actor_id TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  body_json TEXT NOT NULL,
  reply_json TEXT NOT NULL,
  first_seq INTEGER NOT NULL,
  last_seq INTEGER NOT NULL,
  PRIMARY KEY(run_id, cmd_seq),
  UNIQUE(run_id, command_id),
  UNIQUE(run_id, actor_id, idem_key),
  CHECK(first_seq <= last_seq)
);

CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  cmd_seq INTEGER NOT NULL,
  ts_ms INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY(run_id, seq),
  FOREIGN KEY(run_id, cmd_seq) REFERENCES commands(run_id, cmd_seq)
);

CREATE INDEX IF NOT EXISTS event_time ON events(run_id, ts_ms, seq);
CREATE INDEX IF NOT EXISTS event_kind ON events(run_id, kind, seq);

CREATE TABLE IF NOT EXISTS snapshots (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  cmd_seq INTEGER NOT NULL,
  last_seq INTEGER NOT NULL,
  path TEXT NOT NULL,
  digest TEXT NOT NULL,
  version INTEGER NOT NULL,
  PRIMARY KEY(run_id, cmd_seq)
);

CREATE TABLE IF NOT EXISTS outbox (
  run_id TEXT NOT NULL,
  reservation_id TEXT NOT NULL,
  cmd_seq INTEGER NOT NULL,
  state TEXT NOT NULL,
  request_ref TEXT NOT NULL,
  PRIMARY KEY(run_id, reservation_id),
  FOREIGN KEY(run_id, cmd_seq) REFERENCES commands(run_id, cmd_seq)
);

CREATE TABLE IF NOT EXISTS timers (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  timer_id TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  priority INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  state TEXT NOT NULL,
  PRIMARY KEY(run_id, timer_id)
);
"""


class JournalWriteError(RuntimeError):
    """Raised when persisting a committed command fails."""


class IdempotencyConflict(ValueError):
    """Raised when the same (run_id, actor_id, idem_key) is reused with a different fingerprint."""


class EventJournal:
    """Single-writer SQLite WAL journal for one run directory."""

    def __init__(self, run_dir: Path, fault_hook: Optional[Callable[[str], None]] = None):
        self.run_dir = Path(run_dir)
        self.snapshots_dir = self.run_dir / "snapshots"
        self.inputs_dir = self.run_dir / "inputs"
        self.exports_dir = self.run_dir / "exports"
        for d in (self.run_dir, self.snapshots_dir, self.inputs_dir, self.exports_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = self.run_dir / "journal.sqlite"
        self.fault_hook = fault_hook
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(DDL)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = FULL")

    def close(self) -> None:
        self.conn.close()

    def create_run(self, run_id: str, manifest: Dict[str, Any], status: str = "RUNNING") -> None:
        manifest_str = canonical_json(manifest)
        (self.run_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8"
        )
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO runs(run_id, manifest_json, last_cmd_seq, last_seq, status) VALUES (?, ?, 0, 0, ?)",
                (run_id, manifest_str, status),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def update_run_status(self, run_id: str, status: str) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status, run_id))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        return {
            "run_id": row["run_id"],
            "manifest": json.loads(row["manifest_json"]),
            "last_cmd_seq": row["last_cmd_seq"],
            "last_seq": row["last_seq"],
            "status": row["status"],
        }

    def lookup_idempotency(self, run_id: str, actor_id: str, idem_key: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT cmd_seq, command_id, fingerprint, reply_json, first_seq, last_seq "
            "FROM commands WHERE run_id = ? AND actor_id = ? AND idem_key = ?",
            (run_id, actor_id, idem_key),
        ).fetchone()
        if not row:
            return None
        return {
            "cmd_seq": row["cmd_seq"],
            "command_id": row["command_id"],
            "fingerprint": row["fingerprint"],
            "reply": json.loads(row["reply_json"]),
            "first_seq": row["first_seq"],
            "last_seq": row["last_seq"],
        }

    def get_command_by_id(self, run_id: str, command_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT cmd_seq, command_id, ts_ms, actor_id, idem_key, reply_json, first_seq, last_seq "
            "FROM commands WHERE run_id = ? AND command_id = ?",
            (run_id, command_id),
        ).fetchone()
        if not row:
            return None
        return {
            "cmd_seq": row["cmd_seq"],
            "command_id": row["command_id"],
            "ts_ms": row["ts_ms"],
            "actor_id": row["actor_id"],
            "idem_key": row["idem_key"],
            "reply": json.loads(row["reply_json"]),
            "first_seq": row["first_seq"],
            "last_seq": row["last_seq"],
        }

    def commit_command(
        self,
        run_id: str,
        cmd_seq: int,
        command_id: str,
        ts_ms: int,
        actor_id: str,
        idem_key: str,
        fingerprint: str,
        envelope: Dict[str, Any],
        reply: Dict[str, Any],
        events: List[Dict[str, Any]],
        outbox_ops: Optional[List[Dict[str, Any]]] = None,
        timer_ops: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[int, int]:
        """Atomically persist command, all events, outbox transitions, timers, and run watermarks."""
        if self.fault_hook:
            try:
                self.fault_hook("before_command")
            except Exception as exc:
                raise JournalWriteError(f"Failed before committing cmd_seq={cmd_seq}: {exc}") from exc

        if events:
            first_seq = int(events[0]["seq"])
            last_seq = int(events[-1]["seq"])
        else:
            row = self.conn.execute("SELECT last_seq FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            cur = int(row["last_seq"]) if row else 0
            first_seq = cur
            last_seq = cur

        body_json = canonical_json(envelope)
        reply_json = canonical_json(reply)

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "INSERT INTO commands(run_id, cmd_seq, command_id, ts_ms, actor_id, idem_key, fingerprint, "
                "body_json, reply_json, first_seq, last_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, cmd_seq, command_id, ts_ms, actor_id, idem_key, fingerprint, body_json, reply_json, first_seq, last_seq),
            )
            for idx, ev in enumerate(events):
                if idx == 1 and self.fault_hook:
                    self.fault_hook("mid_events")
                self.conn.execute(
                    "INSERT INTO events(run_id, seq, cmd_seq, ts_ms, kind, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, int(ev["seq"]), cmd_seq, int(ev["ts_ms"]), str(ev["kind"]), str(ev["payload_json"])),
                )
            for ob in (outbox_ops or []):
                op = ob.get("op", "upsert")
                if op == "upsert":
                    self.conn.execute(
                        "INSERT INTO outbox(run_id, reservation_id, cmd_seq, state, request_ref) "
                        "VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(run_id, reservation_id) DO UPDATE SET state = excluded.state, request_ref = excluded.request_ref",
                        (run_id, ob["reservation_id"], cmd_seq, ob["state"], ob.get("request_ref", "{}")),
                    )
                elif op == "update_state":
                    updated = self.conn.execute(
                        "UPDATE outbox SET state = ? WHERE run_id = ? AND reservation_id = ?",
                        (ob["state"], run_id, ob["reservation_id"]),
                    )
                    if updated.rowcount != 1:
                        raise JournalWriteError("Missing reservation outbox row")
            for tm in (timer_ops or []):
                if tm["op"] == "schedule":
                    self.conn.execute(
                        "INSERT OR REPLACE INTO timers(run_id, timer_id, ts_ms, priority, kind, payload_json, state) "
                        "VALUES (?, ?, ?, ?, ?, ?, 'PENDING')",
                        (run_id, tm["timer_id"], int(tm["ts_ms"]), int(tm["priority"]), tm["kind"], canonical_json(tm["payload"])),
                    )
                elif tm["op"] == "consume":
                    self.conn.execute(
                        "UPDATE timers SET state = 'CONSUMED' WHERE run_id = ? AND timer_id = ?",
                        (run_id, tm["timer_id"]),
                    )
            self.conn.execute(
                "UPDATE runs SET last_cmd_seq = ?, last_seq = ? WHERE run_id = ?",
                (cmd_seq, last_seq, run_id),
            )
            self.conn.execute("COMMIT")
        except Exception as exc:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise JournalWriteError(f"Failed committing cmd_seq={cmd_seq}: {exc}") from exc

        if self.fault_hook:
            self.fault_hook("after_commit")
        return first_seq, last_seq

    def save_snapshot(self, run_id: str, cmd_seq: int, last_seq: int, snapshot_json: str,
                      digest: str, version: int = 1, runtime_meta: Optional[Dict[str, Any]] = None) -> Path:
        """Atomically write snapshot file + fsync + rename, then register in snapshots table."""
        filename = f"snap_{cmd_seq:08d}.json"
        final_path = self.snapshots_dir / filename
        tmp_path = self.snapshots_dir / f"{filename}.tmp"
        wrapper = {
            "version": version,
            "run_id": run_id,
            "cmd_seq": cmd_seq,
            "last_seq": last_seq,
            "digest": digest,
            "core_snapshot": snapshot_json,
            "runtime_meta": runtime_meta or {},
        }
        raw = canonical_json(wrapper).encode("utf-8")
        with open(tmp_path, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, final_path)

        rel_path = f"snapshots/{filename}"
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR REPLACE INTO snapshots(run_id, cmd_seq, last_seq, path, digest, version) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, cmd_seq, last_seq, rel_path, digest, version),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return final_path

    def list_snapshots(self, run_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT cmd_seq, last_seq, path, digest, version FROM snapshots WHERE run_id = ? ORDER BY cmd_seq DESC",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def load_commands(self, run_id: str, after_cmd_seq: int = 0) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT cmd_seq, command_id, ts_ms, actor_id, idem_key, fingerprint, body_json, reply_json, first_seq, last_seq "
            "FROM commands WHERE run_id = ? AND cmd_seq > ? ORDER BY cmd_seq ASC",
            (run_id, after_cmd_seq),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "cmd_seq": r["cmd_seq"],
                "command_id": r["command_id"],
                "ts_ms": r["ts_ms"],
                "actor_id": r["actor_id"],
                "idem_key": r["idem_key"],
                "fingerprint": r["fingerprint"],
                "envelope": json.loads(r["body_json"]),
                "reply": json.loads(r["reply_json"]),
                "first_seq": r["first_seq"],
                "last_seq": r["last_seq"],
            })
        return out

    def load_events(self, run_id: str, after_seq: int = 0, up_to_seq: Optional[int] = None) -> List[Dict[str, Any]]:
        if up_to_seq is not None:
            rows = self.conn.execute(
                "SELECT seq, cmd_seq, ts_ms, kind, payload_json FROM events "
                "WHERE run_id = ? AND seq > ? AND seq <= ? ORDER BY seq ASC",
                (run_id, after_seq, up_to_seq),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT seq, cmd_seq, ts_ms, kind, payload_json FROM events "
                "WHERE run_id = ? AND seq > ? ORDER BY seq ASC",
                (run_id, after_seq),
            ).fetchall()
        return [
            {
                "v": 1,
                "seq": r["seq"],
                "cmd_seq": r["cmd_seq"],
                "ts_ms": r["ts_ms"],
                "kind": r["kind"],
                "payload_json": r["payload_json"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    def load_events_for_command(self, run_id: str, cmd_seq: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT seq, cmd_seq, ts_ms, kind, payload_json FROM events "
            "WHERE run_id = ? AND cmd_seq = ? ORDER BY seq ASC",
            (run_id, cmd_seq),
        ).fetchall()
        return [
            {
                "v": 1,
                "seq": r["seq"],
                "cmd_seq": r["cmd_seq"],
                "ts_ms": r["ts_ms"],
                "kind": r["kind"],
                "payload_json": r["payload_json"],
            }
            for r in rows
        ]

    def snap_seq_to_command_boundary(self, run_id: str, target_seq: int) -> int:
        """Per §11.3 rule 1: if target_seq lands inside a command, snap back to previous complete command boundary."""
        row = self.conn.execute(
            "SELECT MAX(last_seq) AS boundary FROM commands WHERE run_id = ? AND last_seq <= ?",
            (run_id, target_seq),
        ).fetchone()
        return int(row["boundary"]) if (row and row["boundary"] is not None) else 0

    def load_outbox(self, run_id: str, states: Optional[Tuple[str, ...]] = None) -> List[Dict[str, Any]]:
        if states:
            placeholders = ",".join("?" for _ in states)
            rows = self.conn.execute(
                f"SELECT reservation_id, cmd_seq, state, request_ref FROM outbox "
                f"WHERE run_id = ? AND state IN ({placeholders}) ORDER BY cmd_seq ASC",
                (run_id, *states),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT reservation_id, cmd_seq, state, request_ref FROM outbox WHERE run_id = ? ORDER BY cmd_seq ASC",
                (run_id,),
            ).fetchall()
        return [
            {
                "reservation_id": r["reservation_id"],
                "cmd_seq": r["cmd_seq"],
                "state": r["state"],
                "request_ref": json.loads(r["request_ref"]),
            }
            for r in rows
        ]

    def load_pending_timers(self, run_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT timer_id, ts_ms, priority, kind, payload_json FROM timers "
            "WHERE run_id = ? AND state = 'PENDING' ORDER BY ts_ms ASC, priority ASC, timer_id ASC",
            (run_id,),
        ).fetchall()
        return [
            {
                "timer_id": r["timer_id"],
                "ts_ms": r["ts_ms"],
                "priority": r["priority"],
                "kind": r["kind"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in rows
        ]

    def export_jsonl(self, run_id: str, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        events = self.load_events(run_id)
        with open(out_path, "w", encoding="utf-8") as f:
            for ev in events:
                line = {
                    "v": ev["v"],
                    "seq": ev["seq"],
                    "cmd_seq": ev["cmd_seq"],
                    "ts_ms": ev["ts_ms"],
                    "kind": ev["kind"],
                    "payload": ev["payload"],
                }
                f.write(canonical_json(line) + "\n")
        return out_path
