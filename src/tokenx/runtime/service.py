"""RunManager: manages single active writable run (RUN_BUSY guard), historical runs, and read-only replays (§10.2)."""
from __future__ import annotations

import json
import threading
import time
from uuid import uuid4
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokenx.config import ROOT_DIR, load_config, paper_config
from tokenx.schemas.models import validate_run_id
from tokenx.data.projections import ReplayViewSession
from tokenx.runtime.sequencer import RunRuntime
from tokenx.storage.journal import EventJournal


class RunBusyError(RuntimeError):
    """Raised when attempting to create a new writable run while another run is still active."""


class RunManager:
    """Top-level run registry for HTTP/WS server and CLI."""

    def __init__(self, storage_root: Optional[Path] = None):
        self.storage_root = Path(storage_root or (ROOT_DIR / "var" / "runs"))
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.active_run: Optional[RunRuntime] = None
        self.replays: Dict[str, ReplayViewSession] = {}
        self._replay_counter = 0
        self._run_counter = 0

    def open_paper(self, provider, run_id=None, competition=None, autonomous=False):
        """Only the explicit local launcher can inject a live provider."""
        with self._lock:
            if self.active_run:
                raise RunBusyError("Run already active")
            if (competition == "market-demo") != provider.simulated:
                raise ValueError("模拟与真实网关不可互换")
            cfg = paper_config(provider.discover(), competition)
            default_id = ("market-demo-" + uuid4().hex if provider.simulated else
                          (competition or "paper") + "-" + cfg.start[:7].replace("-", ""))
            run_id = validate_run_id(run_id or default_id)
            directory = self.storage_root / run_id
            manifest_path = directory / "manifest.json"
            if manifest_path.exists():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (manifest["mode"], manifest["scenario"], manifest["run_id"]) != ("PAPER", "paper_live", run_id):
                    raise ValueError("Not a PAPER run")
                cfg = load_config(override_dict=manifest["config"])
                if cfg.raw.get("competition", {}).get("profile") != competition:
                    raise ValueError("运行配置不匹配，请使用独立的市场运行 ID")
                if competition and manifest.get("meter_version") != cfg.raw["competition"]["meter"]:
                    raise ValueError("计量版本不匹配")
                if manifest["config_digest"] != cfg.digest:
                    raise ValueError("Configuration digest mismatch")
                if not (directory / "journal.sqlite").is_file():
                    raise ValueError("PAPER journal missing")
            self.active_run = RunRuntime(run_id, cfg, directory, mode="PAPER", live_provider=provider,
                                         autonomous=autonomous)
            return self.active_run

    def create_run(
        self,
        scenario: str = "classroom",
        seed: int = 42,
        mode: str = "SIM",
        market_mode: Optional[str] = None,
        run_id: Optional[str] = None,
        pause_at: Optional[str] = None,
        replace_stopped: bool = True,
        days_override: Optional[int] = None,
    ) -> RunRuntime:
        with self._lock:
            if self.active_run is not None and not self.active_run.stopped:
                raise RunBusyError(
                    f"Active writable run '{self.active_run.run_id}' is still running. Stop it before creating a new run."
                )
            if self.active_run is not None and replace_stopped:
                self.active_run.close()
                self.active_run = None

            override = {}
            if pause_at is not None:
                override["pause_at"] = pause_at
            cfg = load_config(scenario=scenario, seed=seed, market_mode=market_mode, override_dict=override or None)

            if run_id is None:
                self._run_counter += 1
                ts_tag = time.strftime("%Y%m%d-%H%M%S")
                run_id = f"{scenario}-{ts_tag}-{self._run_counter:02d}"

            run_dir = self.storage_root / run_id
            if run_dir.exists():
                self._run_counter += 1
                run_id = f"{run_id}-{self._run_counter:02d}"
                run_dir = self.storage_root / run_id

            rt = RunRuntime(run_id=run_id, cfg=cfg, run_dir=run_dir, mode=mode, days_override=days_override)
            self.active_run = rt
            return rt

    def get_active_run(self, run_id: str) -> Optional[RunRuntime]:
        with self._lock:
            if self.active_run and self.active_run.run_id == run_id:
                return self.active_run
            return None

    def list_runs(self) -> List[Dict[str, Any]]:
        out = []
        with self._lock:
            active_id = self.active_run.run_id if self.active_run else None
        for d in sorted(self.storage_root.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            mf = d / "manifest.json"
            db = d / "journal.sqlite"
            if not mf.exists() or not db.exists():
                continue
            try:
                manifest = json.loads(mf.read_text(encoding="utf-8"))
                if active_id == d.name and self.active_run:
                    last_seq = self.active_run.engine.last_seq()
                    last_cmd = self.active_run.engine.last_cmd_seq()
                    status = "PAUSED" if self.active_run.paused else "RUNNING"
                    if self.active_run.stopped:
                        status = "STOPPED"
                else:
                    j = EventJournal(d)
                    info = j.get_run(d.name)
                    j.close()
                    last_seq = info["last_seq"] if info else 0
                    last_cmd = info["last_cmd_seq"] if info else 0
                    status = info["status"] if info else "STOPPED"
                out.append({
                    "run_id": d.name,
                    "scenario": manifest.get("scenario"),
                    "seed": manifest.get("seed"),
                    "mode": manifest.get("mode", "SIM"),
                    "market_mode": manifest.get("market_mode"),
                    "config_digest": manifest.get("config_digest"),
                    "last_seq": last_seq,
                    "last_cmd_seq": last_cmd,
                    "status": status,
                    "writable": (active_id == d.name and self.active_run is not None and not self.active_run.stopped),
                })
            except Exception:
                continue
        return out

    def create_replay(self, source_run_id: str, target_seq: Optional[int] = None) -> ReplayViewSession:
        run_dir = self.storage_root / source_run_id
        if not (run_dir / "journal.sqlite").exists() or not (run_dir / "manifest.json").exists():
            raise FileNotFoundError(f"Source run '{source_run_id}' not found.")
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        j = EventJournal(run_dir)
        with self._lock:
            self._replay_counter += 1
            rid = f"replay-{self._replay_counter:04d}"
            sess = ReplayViewSession(rid, source_run_id, j, manifest, target_seq=target_seq)
            self.replays[rid] = sess
            return sess

    def get_replay(self, replay_id: str) -> Optional[ReplayViewSession]:
        with self._lock:
            return self.replays.get(replay_id)

    def shutdown(self) -> None:
        with self._lock:
            if self.active_run:
                self.active_run.close()
                self.active_run = None
            for r in self.replays.values():
                try:
                    r.journal.close()
                except Exception:
                    pass
            self.replays.clear()
