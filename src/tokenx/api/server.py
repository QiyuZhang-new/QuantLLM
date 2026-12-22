"""HTTP/1.1 REST API + RFC 6455 WebSocket + Offline Static UI server (§10.1–10.4)."""
from __future__ import annotations

import json
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from tokenx.api.auth import AuthManager, SessionInfo
from tokenx.api.ws import serve_websocket
from tokenx.config import ROOT_DIR, canonical_json, sha256_hex
from tokenx.runtime.service import RunBusyError, RunManager
from tokenx.schemas.models import (
    SCHEMA_VERSION,
    ValidationError,
    build_openapi_spec,
    validate_control_request,
    validate_order_request,
    validate_replace_request,
    validate_run_id,
    validate_run_request,
    validate_shock_request,
    validate_task_request,
)
from tokenx.storage.journal import IdempotencyConflict

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB
WEB_DIST_DIR = ROOT_DIR / "web" / "dist"


class TokenXHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], handler_cls, run_manager: RunManager, auth: AuthManager):
        super().__init__(server_address, handler_cls)
        self.run_manager = run_manager
        self.auth = auth
        self.run_create_idem: Dict[str, Tuple[str, Dict[str, Any]]] = {}  # idem_key -> (fp, resp)
        self.idem_lock = threading.Lock()


class TokenXRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy access logs (and never log auth headers/tokens!)
        return

    # --- Response helpers ---

    def _send_json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_error_json(
        self,
        status: int,
        code: str,
        message: str,
        retryable: bool = False,
        command_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        last_seq: int = 0,
    ) -> None:
        self._send_json(
            status,
            {
                "command_id": command_id,
                "code": code,
                "retryable": retryable,
                "message": message,
                "details": details or {},
                "last_seq": last_seq,
            },
        )

    def _read_json_body(self) -> Any:
        cl_hdr = self.headers.get("Content-Length")
        if not cl_hdr:
            return {}
        try:
            length = int(cl_hdr)
        except ValueError:
            raise ValidationError("BAD_CONTENT_LENGTH", "Invalid Content-Length header.", status_code=400)
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValidationError("PAYLOAD_TOO_LARGE", "Request body exceeds 1 MiB limit.", status_code=413)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValidationError("BAD_JSON", f"Malformed UTF-8 JSON: {exc}", status_code=400) from exc

    def _auth_session(self) -> Optional[SessionInfo]:
        return self.server.auth.authenticate(
            self.headers.get("Cookie"),
            self.headers.get("Authorization"),
        )

    def _require_auth(self) -> Optional[SessionInfo]:
        sess = self._auth_session()
        if not sess:
            self._send_error_json(401, "UNAUTHORIZED", "Valid session cookie or Bearer credential required.")
            return None
        return sess

    def _require_write_checks(self, sess: SessionInfo, require_idem: bool = True) -> Optional[str]:
        ok, err = self.server.auth.verify_write_csrf(
            sess,
            self.headers.get("X-CSRF-Token"),
            self.headers.get("Origin"),
            self.headers.get("Host"),
        )
        if not ok:
            self._send_error_json(403, err, "CSRF token or Origin verification failed.")
            return None
        idem = self.headers.get("Idempotency-Key")
        if require_idem and (not idem or not idem.strip()):
            self._send_error_json(400, "MISSING_IDEMPOTENCY_KEY", "Write requests require Idempotency-Key header.")
            return None
        return idem.strip() if idem else None

    def _fingerprint(self, method: str, path: str, target_account: Optional[str], parsed_body: Any) -> str:
        payload = {
            "v": SCHEMA_VERSION,
            "method": method,
            "path": path,
            "account_id": target_account,
            "body": parsed_body,
        }
        return sha256_hex(canonical_json(payload).encode("utf-8"))

    # --- Static file serving (100% offline UI) ---

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        if ".." in clean or clean.startswith("/"):
            self._send_error_json(400, "INVALID_PATH", "Illegal static file path.")
            return
        file_path = (WEB_DIST_DIR / clean).resolve()
        if not str(file_path).startswith(str(WEB_DIST_DIR.resolve())) or not file_path.is_file():
            # SPA fallback for client routes (/terminal, /tasks, /strategies, /indices, /control)
            file_path = (WEB_DIST_DIR / "index.html").resolve()
            if not file_path.is_file():
                self._send_error_json(404, "NOT_FOUND", "Static asset not found.")
                return
        ctype, _ = mimetypes.guess_type(str(file_path))
        if file_path.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif file_path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif file_path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        raw = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    # --- HTTP Method Dispatch ---

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # WebSocket Upgrade on /api/v1/ws/runs/{run_id}
        if path.startswith("/api/v1/ws/runs/"):
            self._handle_ws_upgrade(path, qs)
            return

        if not path.startswith("/api/") and path not in ("/health", "/ready"):
            self._serve_static(path)
            return

        try:
            self._dispatch_get(path, qs)
        except ValidationError as ve:
            self._send_error_json(ve.status_code, ve.code, ve.message, details=ve.details)
        except Exception as exc:
            self._send_error_json(500, "INTERNAL_ERROR", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            self._dispatch_post(path, qs)
        except ValidationError as ve:
            self._send_error_json(ve.status_code, ve.code, ve.message, details=ve.details)
        except IdempotencyConflict as ic:
            self._send_error_json(409, "IDEMPOTENCY_CONFLICT", str(ic))
        except RunBusyError as rb:
            self._send_error_json(409, "RUN_BUSY", str(rb))
        except FileNotFoundError as fnf:
            self._send_error_json(404, "NOT_FOUND", str(fnf))
        except Exception as exc:
            self._send_error_json(500, "INTERNAL_ERROR", str(exc))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/session":
            sess = self._auth_session()
            if sess and not sess.is_bearer:
                self.server.auth.delete_session(sess.session_id)
            self._send_json(
                200,
                {"ok": True},
                extra_headers={"Set-Cookie": "tokenx_sid=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"},
            )
            return
        self._send_error_json(404, "NOT_FOUND", "Unknown DELETE route.")

    # --- WebSocket Upgrade ---

    def _handle_ws_upgrade(self, path: str, qs: Dict[str, Any]) -> None:
        # Reject tokens passed in URL query string per §10.1!
        if "token" in qs or "key" in qs or "credential" in qs:
            self._send_error_json(400, "TOKEN_IN_URL_FORBIDDEN", "Credentials must never be passed in WebSocket URL.")
            return
        ws_key = self.headers.get("Sec-WebSocket-Key")
        if not ws_key or self.headers.get("Upgrade", "").lower() != "websocket":
            self._send_error_json(400, "BAD_WEBSOCKET", "Missing WebSocket upgrade headers.")
            return
        sess = self._auth_session()
        if not sess:
            self._send_error_json(401, "UNAUTHORIZED", "Authentication required for WebSocket.")
            return
        run_id = path[len("/api/v1/ws/runs/"):].strip("/")
        try:
            validate_run_id(run_id)
        except ValidationError as ve:
            self._send_error_json(400, ve.code, ve.message)
            return
        rt = self.server.run_manager.get_active_run(run_id)
        if not rt:
            self._send_error_json(404, "RUN_NOT_FOUND", f"Active run '{run_id}' not found.")
            return
        self.close_connection = True
        serve_websocket(self.connection, rt, sess, ws_key)

    # --- GET Dispatch ---

    def _resolve_read_target(self, run_or_replay_id: str, is_replay: bool = False):
        if is_replay:
            rep = self.server.run_manager.get_replay(run_or_replay_id)
            if not rep:
                return None, None
            return rep, rep.projection
        validate_run_id(run_or_replay_id)
        rt = self.server.run_manager.get_active_run(run_or_replay_id)
        if not rt:
            return None, None
        return rt, rt.projection

    def _dispatch_get(self, path: str, qs: Dict[str, Any]) -> None:
        rm: RunManager = self.server.run_manager

        if path in ("/health", "/api/v1/health"):
            self._send_json(200, {"status": "ok", "ts_wall_ms": int(time.time() * 1000)})
            return

        if path in ("/ready", "/api/v1/ready"):
            rt = rm.active_run
            self._send_json(200, {
                "ready": True,
                "active_run_id": rt.run_id if rt else None,
                "journal_last_seq": rt.engine.last_seq() if rt else 0,
                "projection_last_seq": rt.projection.last_seq if rt else 0,
                "writer_alive": (rt is not None and not rt.engine.is_halted_fatal()),
            })
            return

        if path == "/api/v1/openapi.json":
            self._send_json(200, build_openapi_spec())
            return

        if path == "/api/v1/session":
            sess = self._auth_session()
            if not sess:
                self._send_json(200, {"authenticated": False})
                return
            rt = rm.active_run
            accts = sorted(rt.projection.accounts.keys()) if rt else []
            self._send_json(200, {
                "authenticated": True,
                "role": sess.role,
                "actor_id": sess.actor_id,
                "account_id": sess.bound_account_id,
                "csrf_token": sess.csrf_token,
                "available_accounts": accts if sess.role == "operator" else ([sess.bound_account_id] if sess.bound_account_id else []),
            })
            return

        if path == "/api/v1/runs":
            sess = self._require_auth()
            if not sess:
                return
            self._send_json(200, {"runs": rm.list_runs()})
            return

        # Support both /api/v1/runs/{id}/... and /api/v1/replays/{id}/...
        is_replay = False
        if path.startswith("/api/v1/runs/"):
            rest = path[len("/api/v1/runs/"):]
        elif path.startswith("/api/v1/replays/"):
            rest = path[len("/api/v1/replays/"):]
            is_replay = True
        else:
            self._send_error_json(404, "NOT_FOUND", f"Unknown GET path: {path}")
            return

        parts = [p for p in rest.split("/") if p]
        if len(parts) < 2:
            self._send_error_json(404, "NOT_FOUND", "Incomplete run path.")
            return

        sess = self._require_auth()
        if not sess:
            return

        entity_id = parts[0]
        sub = parts[1]
        target, proj = self._resolve_read_target(entity_id, is_replay=is_replay)
        if not target or not proj:
            self._send_error_json(404, "RUN_NOT_FOUND", f"Target '{entity_id}' not found.")
            return

        if sub == "live":
            if is_replay or not target.live or not self.server.auth.can_view_account(sess, "BUYER"):
                self._send_error_json(403, "FORBIDDEN", "PAPER buyer access required.")
            elif len(parts) == 2:
                self._send_json(200, target.live.market(operator=sess.role == "operator"))
            elif len(parts) == 4 and parts[2] == "calls":
                self._send_json(200, target.live.status(parts[3], sess.actor_id))
            else:
                self._send_error_json(404, "NOT_FOUND", "Unknown delivery.")
            return

        if sub == "state":
            if is_replay:
                self._send_json(200, {
                    "replay_id": target.replay_id,
                    "source_run_id": target.source_run_id,
                    "mode": "REPLAY",
                    "read_only": True,
                    "actual_seq": target.actual_seq,
                    "max_seq": target.max_seq,
                    "ts_ms": proj.last_ts_ms,
                    "phases": {iid: i.get("phase") for iid, i in proj.instruments.items()},
                })
            else:
                self._send_json(200, target.get_state())
            return

        if sub == "snapshot":
            inst = qs.get("instrument_id", [None])[0]
            depth = int(qs.get("depth", ["10"])[0])
            req_acct = qs.get("account_id", [None])[0]
            cut_seq_s = qs.get("cut_seq", [None])[0]
            eff_acct = None
            if sess.role == "trader":
                eff_acct = sess.bound_account_id
            elif sess.role == "operator":
                eff_acct = req_acct or sess.bound_account_id

            if cut_seq_s is not None and not is_replay:
                cut_seq = int(cut_seq_s)
                snap = proj.get_pinned_snapshot(cut_seq, instrument_id=inst, depth=depth, account_id=eff_acct, role=sess.role)
                if snap is None:
                    self._send_error_json(409, "SNAPSHOT_GONE", f"Pinned snapshot for cut_seq={cut_seq} expired; resubscribe.", retryable=True)
                    return
                self._send_json(200, snap)
                return
            self._send_json(200, proj.build_scoped_snapshot(instrument_id=inst, depth=depth, account_id=eff_acct, role=sess.role))
            return

        if sub == "instruments":
            self._send_json(200, {"instruments": [dict(proj.instruments[k]) for k in sorted(proj.instruments.keys())]})
            return

        if sub == "book":
            iid = qs.get("instrument_id", [sorted(proj.instruments.keys())[0] if proj.instruments else ""])[0]
            depth = int(qs.get("depth", ["10"])[0])
            self._send_json(200, proj.get_book(iid, depth=depth))
            return

        if sub == "trades":
            iid = qs.get("instrument_id", [sorted(proj.instruments.keys())[0] if proj.instruments else ""])[0]
            from_ms = int(qs["from_ms"][0]) if "from_ms" in qs else None
            to_ms = int(qs["to_ms"][0]) if "to_ms" in qs else None
            limit = min(1000, int(qs.get("limit", ["200"])[0]))
            trades = proj.get_trades(iid, from_ms=from_ms, to_ms=to_ms, limit=limit)
            if sess.role == "observer":
                trades = [
                    {k: t[k] for k in ("trade_id", "instrument_id", "px_ticks", "qty_lots", "turnover_u", "aggressor", "auction_id", "ts_ms", "seq") if k in t}
                    for t in trades
                ]
            self._send_json(200, {"instrument_id": iid, "trades": trades})
            return

        if sub == "bars":
            iid = qs.get("instrument_id", [sorted(proj.instruments.keys())[0] if proj.instruments else ""])[0]
            interval = qs.get("interval", ["1m"])[0]
            from_ms = int(qs["from_ms"][0]) if "from_ms" in qs else None
            to_ms = int(qs["to_ms"][0]) if "to_ms" in qs else None
            self._send_json(200, {"instrument_id": iid, "interval": interval, "bars": proj.get_bars(iid, interval, from_ms, to_ms)})
            return

        if sub == "quotes":
            self._send_json(200, {"quotes": proj.quotes[-100:]})
            return

        if sub == "indices":
            self._send_json(200, {"indices": proj.indices[-50:]})
            return

        if sub == "metrics":
            m = proj.get_metrics()
            if sess.role == "observer":
                m = dict(m)
                m.pop("market_makers", None)
            self._send_json(200, m)
            return

        if sub == "shocks":
            self._send_json(200, {"shocks": list(proj.shocks.values())})
            return

        # --- Private endpoints below: strictly forbidden for observer ---
        if sess.role == "observer":
            self._send_error_json(403, "FORBIDDEN", "Observer role cannot access private account, order, task, or strategy data.")
            return

        if sub == "orders":
            if len(parts) == 3:
                oid = parts[2]
                detail = proj.get_order_detail(oid)
                if not detail:
                    self._send_error_json(404, "ORDER_NOT_FOUND", "Order not found.")
                    return
                if not self.server.auth.can_view_account(sess, detail["order"]["account_id"]):
                    self._send_error_json(404, "ORDER_NOT_FOUND", "Order not found.")
                    return
                self._send_json(200, detail)
                return
            req_acct = qs.get("account_id", [None])[0]
            if sess.role == "trader":
                eff_acct = sess.bound_account_id
            else:
                eff_acct = req_acct
            status_f = qs.get("status", [None])[0]
            task_f = qs.get("task_id", [None])[0]
            coid_f = qs.get("client_order_id", [None])[0]
            self._send_json(200, {"orders": proj.get_orders(account_id=eff_acct, status=status_f, task_id=task_f, client_order_id=coid_f)})
            return

        if sub == "commands" and not is_replay:
            if len(parts) == 3:
                st = target.get_command_status(command_id=parts[2])
            elif "key" in qs:
                st = target.get_command_status(actor_id=sess.actor_id, idem_key=qs["key"][0])
            else:
                st = None
            if not st:
                self._send_error_json(404, "COMMAND_NOT_FOUND", "Command not found.")
                return
            self._send_json(200, st)
            return

        if sub == "accounts" and len(parts) >= 4:
            acct_id = parts[2]
            leaf = parts[3]
            if not self.server.auth.can_view_account(sess, acct_id):
                self._send_error_json(403, "FORBIDDEN", "Cannot view another account's balances or ledger.")
                return
            if leaf == "balances":
                bal = proj.get_account_balances(acct_id)
                if not bal:
                    self._send_error_json(404, "ACCOUNT_NOT_FOUND", "Account not found.")
                    return
                self._send_json(200, bal)
                return
            if leaf == "ledger":
                iid = qs.get("instrument_id", [None])[0]
                ref_id = qs.get("ref_id", [None])[0]
                self._send_json(200, {"account_id": acct_id, "entries": proj.get_account_ledger(acct_id, iid, ref_id)})
                return

        if sub == "tasks":
            if len(parts) >= 3:
                tid = parts[2]
                t = proj.tasks.get(tid)
                if not t or not self.server.auth.can_view_account(sess, t["account_id"]):
                    self._send_error_json(404, "TASK_NOT_FOUND", "Task not found.")
                    return
                if len(parts) == 4 and parts[3] == "timeline":
                    self._send_json(200, proj.get_task_timeline(tid))
                    return
                self._send_json(200, proj.get_task_timeline(tid))
                return
            req_acct = qs.get("account_id", [None])[0]
            eff_acct = sess.bound_account_id if sess.role == "trader" else req_acct
            items = [dict(t) for t in proj.tasks.values() if (not eff_acct or t.get("account_id") == eff_acct)]
            items.sort(key=lambda x: x.get("created_seq", 0), reverse=True)
            self._send_json(200, {"tasks": items})
            return

        if sub == "strategies":
            items = [
                dict(s) for s in proj.strategies.values()
                if self.server.auth.can_view_account(sess, s.get("account_id", ""))
            ]
            mm_hist = {
                aid: hist[-200:]
                for aid, hist in proj.inventory_history.items()
                if self.server.auth.can_view_account(sess, aid)
            }
            self._send_json(200, {"strategies": items, "inventory_history": mm_hist})
            return

        if sub == "decisions":
            acct_f = qs.get("account_id", [None])[0]
            strat_f = qs.get("strategy_id", [None])[0]
            out = []
            for d in proj.decisions:
                aid = d.get("account_id", "")
                if not self.server.auth.can_view_account(sess, aid):
                    continue
                if acct_f and aid != acct_f:
                    continue
                if strat_f and d.get("strategy_id") != strat_f:
                    continue
                out.append(dict(d))
            self._send_json(200, {"decisions": out[-200:]})
            return

        if sub == "audit" and len(parts) == 3 and parts[2] == "check":
            if sess.role != "operator":
                self._send_error_json(403, "FORBIDDEN", "Audit endpoint requires operator role.")
                return
            if is_replay:
                self._send_json(200, {"mode": "REPLAY", "actual_seq": target.actual_seq, "max_seq": target.max_seq})
            else:
                self._send_json(200, json.loads(target.engine.audit_summary_json()))
            return

        self._send_error_json(404, "NOT_FOUND", f"Unknown route: {path}")

    # --- POST Dispatch ---

    def _dispatch_post(self, path: str, qs: Dict[str, Any]) -> None:
        rm: RunManager = self.server.run_manager

        if path == "/api/v1/session":
            if not self.server.auth.is_valid_origin(self.headers.get("Origin"), self.headers.get("Host")):
                self._send_error_json(403, "BAD_ORIGIN", "Invalid Origin header.")
                return
            body = self._read_json_body()
            cred = body.get("credential")
            if not isinstance(cred, str) or not cred:
                self._send_error_json(400, "MISSING_CREDENTIAL", "Local access credential required.")
                return
            sess = self.server.auth.create_session(cred, account_override=body.get("account_id"))
            if not sess:
                self._send_error_json(401, "INVALID_CREDENTIAL", "Invalid local credential.")
                return
            rt = rm.active_run
            accts = sorted(rt.projection.accounts.keys()) if rt else []
            self._send_json(
                200,
                {
                    "role": sess.role,
                    "actor_id": sess.actor_id,
                    "account_id": sess.bound_account_id,
                    "csrf_token": sess.csrf_token,
                    "available_accounts": accts if sess.role == "operator" else ([sess.bound_account_id] if sess.bound_account_id else []),
                },
                extra_headers={"Set-Cookie": f"tokenx_sid={sess.session_id}; HttpOnly; SameSite=Strict; Path=/"},
            )
            return

        sess = self._require_auth()
        if not sess:
            return

        # Replays
        if path == "/api/v1/replays":
            idem = self._require_write_checks(sess, require_idem=False)
            if idem is None and not sess.is_bearer and not self.headers.get("X-CSRF-Token"):
                return
            body = self._read_json_body()
            src_id = body.get("source_run_id")
            if not isinstance(src_id, str):
                raise ValidationError("MISSING_FIELD", "source_run_id required.")
            validate_run_id(src_id)
            target_seq = body.get("target_seq")
            rep = rm.create_replay(src_id, target_seq=int(target_seq) if target_seq is not None else None)
            self._send_json(201, {
                "replay_id": rep.replay_id,
                "source_run_id": rep.source_run_id,
                "actual_seq": rep.actual_seq,
                "max_seq": rep.max_seq,
                "ts_ms": rep.projection.last_ts_ms,
            })
            return

        if path.startswith("/api/v1/replays/") and path.endswith("/seek"):
            if self._require_write_checks(sess, require_idem=False) is None and not sess.is_bearer and not self.headers.get("X-CSRF-Token"):
                return
            rid = path[len("/api/v1/replays/"):-len("/seek")].strip("/")
            rep = rm.get_replay(rid)
            if not rep:
                self._send_error_json(404, "REPLAY_NOT_FOUND", "Replay session not found.")
                return
            body = self._read_json_body()
            tseq = int(body.get("target_seq", 0))
            self._send_json(200, rep.seek(tseq))
            return

        if path.startswith("/api/v1/replays/"):
            self._send_error_json(403, "READ_ONLY", "Replay sessions are strictly read-only.")
            return

        # Create Run (operator only)
        if path == "/api/v1/runs":
            if sess.role != "operator":
                self._send_error_json(403, "FORBIDDEN", "Creating runs requires operator role.")
                return
            idem = self._require_write_checks(sess, require_idem=True)
            if idem is None:
                return
            req = validate_run_request(self._read_json_body())
            fp = self._fingerprint("POST", path, None, req)
            with self.server.idem_lock:
                if idem in self.server.run_create_idem:
                    prev_fp, prev_resp = self.server.run_create_idem[idem]
                    if prev_fp != fp:
                        raise IdempotencyConflict("Idempotency-Key reused with different run parameters.")
                    self._send_json(200, prev_resp)
                    return
            rt = rm.create_run(
                scenario=req["scenario"],
                seed=req["seed"],
                mode=req["mode"],
                market_mode=req["market_mode"],
                run_id=req["run_id"],
                pause_at=req["pause_at"],
            )
            resp = rt.get_state()
            with self.server.idem_lock:
                self.server.run_create_idem[idem] = (fp, resp)
            self._send_json(201, resp)
            return

        # Run-scoped writes: /api/v1/runs/{run_id}/...
        if not path.startswith("/api/v1/runs/"):
            self._send_error_json(404, "NOT_FOUND", f"Unknown POST route: {path}")
            return

        parts = [p for p in path[len("/api/v1/runs/"):].split("/") if p]
        if len(parts) < 2:
            self._send_error_json(404, "NOT_FOUND", "Incomplete run write path.")
            return

        run_id = validate_run_id(parts[0])
        sub = parts[1]
        rt = rm.get_active_run(run_id)
        if not rt:
            self._send_error_json(404, "RUN_NOT_FOUND", f"Active writable run '{run_id}' not found.")
            return
        if rt.stopped:
            self._send_error_json(409, "READ_ONLY", "Run is stopped and read-only.")
            return

        if sub == "live":
            if not rt.live or not self.server.auth.can_view_account(sess, "BUYER"):
                self._send_error_json(403, "FORBIDDEN", "PAPER buyer access required.")
                return
            idem = self._require_write_checks(sess)
            if idem is None:
                return
            body = self._read_json_body()
            if parts[2:] == ["estimate"]:
                self._send_json(200, rt.live.estimate(body))
            elif parts[2:] == ["quotes"]:
                self._send_json(200, rt.live.quotes.quote(body, sess.actor_id))
            elif parts[2:] == ["inventory", "quote"]:
                self._send_json(200, rt.live.inventory.quote(body, sess.actor_id, sess.role))
            elif parts[2:] == ["inventory", "confirm"]:
                self._send_json(200, rt.live.inventory.confirm(body, sess.actor_id, idem, sess.role))
            elif parts[2:] == ["actions"]:
                if sess.role != "operator" or not rt.live.competition or not rt.live.provider.simulated:
                    self._send_error_json(403, "FORBIDDEN", "Competition operator required.")
                    return
                self._send_json(200, rt.live.competition.step(body, sess.actor_id, idem))
            elif parts[2:] in (["calls"], ["confirm"]):
                result = rt.live.submit(body, sess.actor_id, idem, comparison=parts[2] == "confirm")
                self._send_json(202 if result["state"] == "DISPATCHED" else 200, result)
            elif len(parts) == 5 and parts[2] == "calls" and parts[4] == "reconcile":
                if sess.role != "operator":
                    self._send_error_json(403, "FORBIDDEN", "Only operators may reconcile.")
                    return
                self._send_json(200, rt.live.reconcile(parts[3], body, sess.actor_id, idem))
            else:
                self._send_error_json(404, "NOT_FOUND", "Unknown delivery action.")
            return

        if rt.live and sub in ("control", "tasks", "strategies"):
            self._send_error_json(403, "LIVE_ACTION_DISABLED", "PAPER uses wall time and confirmed deliveries only.")
            return

        # Clock control (operator only)
        if sub == "control":
            if sess.role != "operator":
                self._send_error_json(403, "FORBIDDEN", "Clock control requires operator role.")
                return
            ok, err = self.server.auth.verify_write_csrf(sess, self.headers.get("X-CSRF-Token"), self.headers.get("Origin"), self.headers.get("Host"))
            if not ok:
                self._send_error_json(403, err, "CSRF/Origin failed.")
                return
            req = validate_control_request(self._read_json_body())
            act = req["action"]
            if act in ("START", "RESUME"):
                self._send_json(200, rt.resume())
            elif act == "PAUSE":
                self._send_json(200, rt.pause())
            elif act == "STEP":
                res_steps = []
                for _ in range(req["steps"]):
                    s = rt.step_one()
                    if s is None:
                        break
                    res_steps.append({"kind": s["kind"], "ts_ms": s["ts_ms"]})
                self._send_json(200, rt.get_state(extra={"stepped": res_steps}))
            elif act == "SET_SPEED":
                if req["speed"] is None:
                    raise ValidationError("MISSING_FIELD", "speed required for SET_SPEED.")
                self._send_json(200, rt.set_speed(req["speed"]))
            elif act == "SEEK_FORWARD":
                if req["target_ms"] is None:
                    raise ValidationError("MISSING_FIELD", "target_ms required for SEEK_FORWARD.")
                if req["target_ms"] < rt.queue.now_ms:
                    raise ValidationError("BAD_SEEK", "SEEK_FORWARD cannot seek backwards; use /replays.")
                self._send_json(200, rt.seek_forward(req["target_ms"]))
            elif act == "STOP":
                self._send_json(200, rt.stop())
            return

        # Shocks (operator only, SIM only)
        if sub == "shocks":
            if sess.role != "operator":
                self._send_error_json(403, "FORBIDDEN", "Injecting shocks requires operator role.")
                return
            if rt.mode != "SIM":
                self._send_error_json(409, "SHOCK_SIM_ONLY", "Shocks are only allowed in SIM mode.")
                return
            idem = self._require_write_checks(sess, require_idem=True)
            if idem is None:
                return
            req = validate_shock_request(self._read_json_body())
            fp = self._fingerprint("POST", path, sess.actor_id, req)
            status, rep = rt.submit_external_command("ApplyShock", req, sess.actor_id, "operator", idem, fp, queue_if_paused=False)
            self._send_json(status, rep)
            return

        # Orders
        if sub == "orders":
            idem = self._require_write_checks(sess, require_idem=True)
            if idem is None:
                return
            if len(parts) == 2:
                req = validate_order_request(self._read_json_body())
                eff_acct, ferr = self.server.auth.resolve_target_account(sess, req.get("account_id"))
                if ferr or not eff_acct:
                    self._send_error_json(403, "FORBIDDEN", "Account not authorized for order placement.")
                    return
                req["account_id"] = eff_acct
                fp = self._fingerprint("POST", path, eff_acct, req)
                queue_mode = (qs.get("queue_if_paused", ["false"])[0].lower() == "true")
                status, rep = rt.submit_external_command(
                    "PlaceOrder", req, sess.actor_id if sess.role == "operator" else eff_acct,
                    sess.role, idem, fp, queue_if_paused=queue_mode
                )
                self._send_json(status, rep)
                return

            if len(parts) == 4 and parts[3] == "cancel":
                oid = parts[2]
                body = self._read_json_body()
                reason = str(body.get("reason", "USER_CANCEL"))
                existing_o = rt.projection.orders.get(oid)
                target_acct = existing_o["account_id"] if existing_o else (sess.bound_account_id or "")
                if existing_o and not self.server.auth.can_view_account(sess, existing_o["account_id"]):
                    self._send_error_json(403, "FORBIDDEN", "Cannot cancel another account's order.")
                    return
                payload = {"account_id": target_acct, "order_id": oid, "reason": reason}
                fp = self._fingerprint("POST", path, target_acct, payload)
                status, rep = rt.submit_external_command(
                    "CancelOrder", payload, sess.actor_id if sess.role == "operator" else target_acct,
                    sess.role, idem, fp, queue_if_paused=False
                )
                self._send_json(status, rep)
                return

            if len(parts) == 4 and parts[3] == "replace":
                oid = parts[2]
                req = validate_replace_request(self._read_json_body())
                eff_acct, ferr = self.server.auth.resolve_target_account(sess, req.get("account_id"))
                if ferr or not eff_acct:
                    self._send_error_json(403, "FORBIDDEN", "Account not authorized for order replace.")
                    return
                req["account_id"] = eff_acct
                payload = {"account_id": eff_acct, "old_order_id": oid, "new_order": req}
                fp = self._fingerprint("POST", path, eff_acct, payload)
                status, rep = rt.submit_external_command(
                    "ReplaceOrder", payload, sess.actor_id if sess.role == "operator" else eff_acct,
                    sess.role, idem, fp, queue_if_paused=False
                )
                self._send_json(status, rep)
                return

        # Tasks
        if sub == "tasks":
            idem = self._require_write_checks(sess, require_idem=True)
            if idem is None:
                return
            if len(parts) == 2:
                req = validate_task_request(self._read_json_body())
                eff_acct, ferr = self.server.auth.resolve_target_account(sess, req.get("account_id"))
                if ferr or not eff_acct:
                    self._send_error_json(403, "FORBIDDEN", "Account not authorized to create task.")
                    return
                req["account_id"] = eff_acct
                fp = self._fingerprint("POST", path, eff_acct, req)
                status, rep = rt.submit_external_command(
                    "CreateTask", req, sess.actor_id if sess.role == "operator" else eff_acct,
                    sess.role, idem, fp, queue_if_paused=False
                )
                self._send_json(status, rep)
                return

            if len(parts) == 4 and parts[3] == "cancel":
                tid = parts[2]
                t = rt.projection.tasks.get(tid)
                if not t or not self.server.auth.can_view_account(sess, t["account_id"]):
                    self._send_error_json(404, "TASK_NOT_FOUND", "Task not found.")
                    return
                payload = {"account_id": t["account_id"], "task_id": tid, "reason": "USER_CANCEL", "target_state": "CANCELLED"}
                fp = self._fingerprint("POST", path, t["account_id"], payload)
                status, rep = rt.submit_external_command(
                    "StopTask", payload, sess.actor_id if sess.role == "operator" else t["account_id"],
                    sess.role, idem, fp, queue_if_paused=False
                )
                self._send_json(status, rep)
                return

        # Strategy control
        if sub == "strategies" and len(parts) == 4 and parts[3] == "control":
            idem = self._require_write_checks(sess, require_idem=True)
            if idem is None:
                return
            sid = parts[2]
            st_obj = rt.all_strategies.get(sid)
            if not st_obj:
                self._send_error_json(404, "STRATEGY_NOT_FOUND", "Strategy not found.")
                return
            if not self.server.auth.can_view_account(sess, st_obj.account_id):
                self._send_error_json(403, "FORBIDDEN", "Cannot control another account's strategy.")
                return
            body = self._read_json_body()
            enabled = bool(body.get("enabled", st_obj.enabled))
            params = body.get("params", {})
            cxl = bool(body.get("cancel_open_orders", True))
            st_obj.enabled = enabled
            if isinstance(params, dict) and hasattr(st_obj, "params"):
                st_obj.params.update(params)
            payload = {
                "strategy_id": sid,
                "account_id": st_obj.account_id,
                "enabled": enabled,
                "params_json": canonical_json(params),
                "cancel_open_orders": cxl,
            }
            fp = self._fingerprint("POST", path, st_obj.account_id, payload)
            status, rep = rt.submit_external_command(
                "SetStrategy", payload, sess.actor_id if sess.role == "operator" else st_obj.account_id,
                sess.role, idem, fp, queue_if_paused=False
            )
            self._send_json(status, rep)
            return

        self._send_error_json(404, "NOT_FOUND", f"Unknown POST route: {path}")


class TokenXServer:
    """Lifecycle wrapper around TokenXHTTPServer + RunManager + AuthManager."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        storage_root: Optional[Path] = None,
        initial_scenario: Optional[str] = "classroom",
        seed: int = 42,
        days_override: Optional[int] = None,
        live_provider=None,
        paper_run_id=None,
        competition=None,
        autonomous=False,
    ):
        self.host = host
        self.port = port
        self.run_manager = RunManager(storage_root=storage_root)
        default_acct = "DEMO" if initial_scenario == "classroom" else ("C" if initial_scenario in ("golden", "smoke_market") else "H00")
        self.auth = AuthManager(default_trader_account="BUYER" if live_provider else default_acct)
        if live_provider and (host != "127.0.0.1" or initial_scenario != "paper_live"):
            raise ValueError("PAPER requires local loopback and paper_live")
        # Bind before opening the ledger so a port conflict cannot issue opening quotas.
        self.httpd = TokenXHTTPServer((host, port), TokenXRequestHandler, self.run_manager, self.auth)
        try:
            if live_provider:
                self.run_manager.open_paper(live_provider, paper_run_id, competition, autonomous)
            elif initial_scenario:
                self.run_manager.create_run(scenario=initial_scenario, seed=seed, days_override=days_override)
        except BaseException:
            self.httpd.server_close()
            raise
        self.actual_port = self.httpd.server_address[1]
        self._thread: Optional[threading.Thread] = None

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.run_manager.shutdown()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
