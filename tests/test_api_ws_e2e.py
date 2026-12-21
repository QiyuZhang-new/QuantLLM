"""T19 WS sync/RBAC/cut_seq, T22 offline classroom E2E & zero-CDN static check, T25 API auth/CSRF/idempotency/RUN_BUSY."""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import struct
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tokenx.api.server import TokenXServer
from tokenx.api.ws import compute_ws_accept, read_ws_frame

TZ = ZoneInfo("Asia/Shanghai")


class DualTransportClient:
    """Uses real TCP 127.0.0.1 sockets; falls back to AF_UNIX socketpair wired to httpd if sandbox blocks TCP connect."""

    def __init__(self, srv: TokenXServer):
        self.srv = srv
        self.use_socketpair = False
        try:
            s = socket.create_connection(("127.0.0.1", srv.actual_port), timeout=1)
            s.close()
        except PermissionError:
            self.use_socketpair = True

    def open_socket(self) -> socket.socket:
        if not self.use_socketpair:
            return socket.create_connection(("127.0.0.1", self.srv.actual_port), timeout=5)
        client_s, server_s = socket.socketpair()
        client_s.settimeout(5.0)
        t = threading.Thread(
            target=self.srv.httpd.process_request_thread,
            args=(server_s, ("127.0.0.1", 0)),
            daemon=True,
        )
        t.start()
        return client_s

    def http_req(self, method: str, path: str, body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Host": f"127.0.0.1:{self.srv.actual_port}", "Connection": "close"}
        if headers:
            hdrs.update(headers)
        if data is not None and "Content-Type" not in hdrs:
            hdrs["Content-Type"] = "application/json"
        if data is not None:
            hdrs["Content-Length"] = str(len(data))

        sock = self.open_socket()
        try:
            req_lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in hdrs.items()]
            raw_req = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii") + (data or b"")
            sock.sendall(raw_req)
            resp = http.client.HTTPResponse(sock)
            resp.begin()
            raw_body = resp.read()
            resp_headers = {k: v for k, v in resp.getheaders()}
            ct = resp.getheader("Content-Type") or ""
            if "application/json" in ct:
                parsed = json.loads(raw_body.decode("utf-8"))
            else:
                parsed = raw_body.decode("utf-8", errors="replace")
            return resp.status, resp_headers, parsed
        finally:
            sock.close()

    def ws_connect(self, path: str, auth_header: str) -> socket.socket:
        sock = self.open_socket()
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.srv.actual_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Authorization: {auth_header}\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("WS handshake EOF")
            buf += chunk
        header_text = buf.split(b"\r\n\r\n", 1)[0].decode("ascii")
        assert "101 Switching Protocols" in header_text, header_text
        assert compute_ws_accept(ws_key) in header_text, header_text
        return sock


def ws_encode_client_text(text: str) -> bytes:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    n = len(payload)
    if n < 126:
        hdr = struct.pack("!BB", 0x81, 0x80 | n)
    elif n < 65536:
        hdr = struct.pack("!BBH", 0x81, 0x80 | 126, n)
    else:
        hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return hdr + mask + masked


class TestApiWsE2E(unittest.TestCase):
    def test_t19_t22_t25_full_live_http_ws_and_classroom_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = TokenXServer(
                host="127.0.0.1",
                port=0,
                storage_root=Path(tmp),
                initial_scenario="classroom",
                seed=42,
                days_override=2,
            )
            srv.start_background()
            client = DualTransportClient(srv)
            try:
                op_cred = srv.auth.get_credential_by_role("operator")
                tr_cred = srv.auth.get_credential_by_role("trader")
                ob_cred = srv.auth.get_credential_by_role("observer")

                # 1. Health, Ready, OpenAPI (public, no secret leaked!)
                st, _, health = client.http_req("GET", "/health")
                self.assertEqual(st, 200)
                self.assertNotIn(op_cred, json.dumps(health))
                st, _, ready = client.http_req("GET", "/ready")
                self.assertEqual(st, 200)
                run_id = ready["active_run_id"]
                self.assertIsNotNone(run_id)
                st, _, oa = client.http_req("GET", "/api/v1/openapi.json")
                self.assertEqual(st, 200)
                self.assertEqual(oa["openapi"], "3.1.0")

                # 2. Session Cookie + CSRF enforcement (T25!)
                st, hdrs, sess_data = client.http_req("POST", "/api/v1/session", {"credential": op_cred})
                self.assertEqual(st, 200)
                self.assertEqual(sess_data["role"], "operator")
                csrf = sess_data["csrf_token"]
                set_cookie = hdrs.get("Set-Cookie") or hdrs.get("set-cookie", "")
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                cookie_val = set_cookie.split(";", 1)[0]

                # Missing CSRF with cookie -> 403!
                st_nocsrf, _, err_nc = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/control",
                    {"action": "PAUSE"},
                    headers={"Cookie": cookie_val},
                )
                self.assertEqual(st_nocsrf, 403)
                self.assertEqual(err_nc["code"], "BAD_CSRF")

                # Valid CSRF with cookie succeeds!
                st_ok, _, state_0 = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/control",
                    {"action": "PAUSE"},
                    headers={"Cookie": cookie_val, "X-CSRF-Token": csrf},
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(state_0["paused"])

                # 3. Observer RBAC isolation on REST & WS (T19 & T25!)
                ob_hdr = {"Authorization": f"Bearer {ob_cred}"}
                op_hdr = {"Authorization": f"Bearer {op_cred}"}
                tr_hdr = {"Authorization": f"Bearer {tr_cred}"}

                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/book?instrument_id=FAST-202612", headers=ob_hdr)[0], 200)
                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/accounts/DEMO/balances", headers=ob_hdr)[0], 403)
                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/orders", headers=ob_hdr)[0], 403)
                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/audit/check", headers=tr_hdr)[0], 403)

                # Trader DEMO cannot read DESK balances
                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/accounts/DESK/balances", headers=tr_hdr)[0], 403)
                self.assertEqual(client.http_req("GET", f"/api/v1/runs/{run_id}/accounts/DEMO/balances", headers=tr_hdr)[0], 200)

                # WS rejects token in URL query string!
                st_urltok, _, err_ut = client.http_req("GET", f"/api/v1/ws/runs/{run_id}?token={op_cred}")
                self.assertEqual(st_urltok, 400)
                self.assertEqual(err_ut["code"], "TOKEN_IN_URL_FORBIDDEN")

                # 4. Live WebSocket subscribe -> cut_seq pinned snapshot -> incremental batch (T19!)
                ws_ob = client.ws_connect(f"/api/v1/ws/runs/{run_id}", f"Bearer {ob_cred}")
                ws_op = client.ws_connect(f"/api/v1/ws/runs/{run_id}", f"Bearer {op_cred}")
                try:
                    ws_ob.sendall(ws_encode_client_text(json.dumps({
                        "op": "subscribe",
                        "instruments": ["FAST-202612"],
                        "channels": ["book", "trades", "orders", "balances"],
                    })))
                    _, raw_sub_ob = read_ws_frame(ws_ob)
                    sub_ob = json.loads(raw_sub_ob.decode("utf-8"))
                    self.assertEqual(sub_ob["op"], "subscribed")
                    self.assertNotIn("orders", sub_ob["channels"])
                    self.assertNotIn("balances", sub_ob["channels"])
                    cut_seq_ob = sub_ob["cut_seq"]

                    # Fetch pinned snapshot at cut_seq
                    st_sn, _, snap_ob = client.http_req("GET", f"/api/v1/runs/{run_id}/snapshot?instrument_id=FAST-202612&cut_seq={cut_seq_ob}", headers=ob_hdr)
                    self.assertEqual(st_sn, 200)
                    self.assertEqual(snap_ob["last_seq"], cut_seq_ob)
                    self.assertNotIn("balances", snap_ob)

                    # Non-existent cut_seq -> 409 SNAPSHOT_GONE
                    st_gone, _, err_gone = client.http_req("GET", f"/api/v1/runs/{run_id}/snapshot?cut_seq=999999", headers=ob_hdr)
                    self.assertEqual(st_gone, 409)
                    self.assertEqual(err_gone["code"], "SNAPSHOT_GONE")

                    # Subscribe operator WS
                    ws_op.sendall(ws_encode_client_text(json.dumps({
                        "op": "subscribe",
                        "instruments": ["FAST-202612"],
                        "channels": ["book", "trades", "orders", "balances", "tasks", "clock"],
                        "account_id": "DEMO",
                    })))
                    _, raw_sub_op = read_ws_frame(ws_op)
                    sub_op = json.loads(raw_sub_op.decode("utf-8"))
                    self.assertEqual(sub_op["op"], "subscribed")
                    local_seq_op = sub_op["cut_seq"]

                    # 5. Classroom Demo Walkthrough (T22!):
                    # Advance from 08:54 -> 09:00:05 (through FBA open, DESK/DEMO crossing batch, 09:00 clearing -> CLOB!)
                    day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=TZ)
                    t_090005 = int(round(day0.replace(hour=9, minute=0, second=5).timestamp() * 1000))
                    st_seek, _, seek_res = client.http_req(
                        "POST", f"/api/v1/runs/{run_id}/control",
                        {"action": "SEEK_FORWARD", "target_ms": t_090005},
                        headers=op_hdr,
                    )
                    self.assertEqual(st_seek, 200)
                    self.assertEqual(seek_res["phases"]["FAST-202612"], "CLOB")

                    # Read WS batch on operator & observer -> prev_seq == local_seq, observer gets zero BalanceChanged!
                    ws_op.settimeout(3.0)
                    _, raw_b = read_ws_frame(ws_op)
                    b_op = json.loads(raw_b.decode("utf-8"))
                    self.assertEqual(b_op["op"], "batch")
                    self.assertEqual(b_op["prev_seq"], local_seq_op)
                    self.assertGreater(b_op["last_seq"], local_seq_op)

                    ws_ob.settimeout(3.0)
                    _, raw_b_ob = read_ws_frame(ws_ob)
                    b_ob = json.loads(raw_b_ob.decode("utf-8"))
                    self.assertTrue(all(e["kind"] not in ("BalanceChanged", "OrderAccepted", "LedgerPosted") for e in b_ob["events"]))
                finally:
                    ws_ob.close()
                    ws_op.close()

                # 6. Manual order with Idempotency-Key + 409 conflict check + drilldown!
                ord_body = {
                    "client_order_id": "e2e-demo-1",
                    "instrument_id": "FAST-202612",
                    "side": "BUY",
                    "type": "LIMIT",
                    "tif": "GTC",
                    "post_only": False,
                    "price_ticks": 88,
                    "qty_lots": 2,
                }
                st_o1, _, res_o1 = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/orders", ord_body,
                    headers=dict(tr_hdr, **{"Idempotency-Key": "e2e-k1"}),
                )
                self.assertEqual(st_o1, 201)
                oid1 = res_o1["result"]["order_id"]

                # Same Idempotency-Key + different qty -> 409 IDEMPOTENCY_CONFLICT!
                st_conf, _, err_conf = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/orders", dict(ord_body, qty_lots=3),
                    headers=dict(tr_hdr, **{"Idempotency-Key": "e2e-k1"}),
                )
                self.assertEqual(st_conf, 409)
                self.assertEqual(err_conf["code"], "IDEMPOTENCY_CONFLICT")

                # Order drill-down includes order + trades + ledger
                st_od, _, od = client.http_req("GET", f"/api/v1/runs/{run_id}/orders/{oid1}", headers=tr_hdr)
                self.assertEqual(st_od, 200)
                self.assertEqual(od["order"]["order_id"], oid1)
                self.assertGreater(len(od["ledger"]), 0)

                # 7. Submit Classroom CODE_EVAL Task + Shock (PRICE_CUT + OUTAGE)
                t_1000 = int(round(day0.replace(hour=10, minute=0, second=0).timestamp() * 1000))
                st_tk, _, res_tk = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/tasks",
                    {
                        "client_task_id": "class-code-01",
                        "kind": "CODE_EVAL",
                        "workload_id": "classroom-code-100",
                        "target_count": 10,
                        "budget_u": 6000000,
                        "deadline_ms": t_1000,
                        "allowed_instruments": ["FAST-202612", "PRO-202612"],
                        "allowed_external_models": ["mock-fast", "mock-pro"],
                        "quality_min_bps": 7800,
                        "allow_external": True,
                        "allow_switch": True,
                        "max_parallel": 2,
                        "policy": "DEADLINE",
                        "max_child_lots": 5,
                        "slippage_bps": 200,
                        "auto_sell_surplus": False,
                    },
                    headers=dict(tr_hdr, **{"Idempotency-Key": "e2e-tk-1"}),
                )
                self.assertEqual(st_tk, 201)
                tid = res_tk["result"]["task_id"]

                # Inject PRICE_CUT on PRO-202612 and OUTAGE on mock-pro
                st_sh1, _, _ = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/shocks",
                    {"shock_id": "sh-cut-pro", "kind": "PRICE_CUT", "target_id": "PRO-202612", "effective_ms": 0, "params": {"cut_pct": 50}},
                    headers=dict(op_hdr, **{"Idempotency-Key": "sh-k1"}),
                )
                self.assertEqual(st_sh1, 201)
                seq_before_outage = client.http_req("GET", f"/api/v1/runs/{run_id}/state", headers=op_hdr)[2]["last_seq"]

                st_sh2, _, _ = client.http_req(
                    "POST", f"/api/v1/runs/{run_id}/shocks",
                    {"shock_id": "sh-out-pro", "kind": "OUTAGE", "target_id": "mock-pro", "effective_ms": 0, "duration_ms": 1800000, "params": {}},
                    headers=dict(op_hdr, **{"Idempotency-Key": "sh-k2"}),
                )
                self.assertEqual(st_sh2, 201)

                # Seek forward through task execution to 09:10:00
                t_0910 = int(round(day0.replace(hour=9, minute=10, second=0).timestamp() * 1000))
                client.http_req("POST", f"/api/v1/runs/{run_id}/control", {"action": "SEEK_FORWARD", "target_ms": t_0910}, headers=op_hdr)

                # Verify full causal task timeline!
                st_tl, _, tl = client.http_req("GET", f"/api/v1/runs/{run_id}/tasks/{tid}/timeline", headers=tr_hdr)
                self.assertEqual(st_tl, 200)
                self.assertGreater(tl["task"]["completed_count"], 0)
                self.assertGreater(len(tl["reservations"]), 0)
                self.assertGreater(len(tl["decisions"]), 0)

                # 8. Advance past expiry & verify full accounting audit check!
                t_exp_after = int(round(datetime(2027, 1, 1, 0, 0, 5, tzinfo=TZ).timestamp() * 1000))
                client.http_req("POST", f"/api/v1/runs/{run_id}/control", {"action": "SEEK_FORWARD", "target_ms": t_exp_after}, headers=op_hdr)
                st_aud, _, audit = client.http_req("GET", f"/api/v1/runs/{run_id}/audit/check", headers=op_hdr)
                self.assertEqual(st_aud, 200)
                self.assertTrue(audit["ok"], audit)

                # 9. Read-only REPLAY creation & seek before outage (T22!)
                st_rep, _, rep = client.http_req(
                    "POST", "/api/v1/replays",
                    {"source_run_id": run_id, "target_seq": seq_before_outage},
                    headers=op_hdr,
                )
                self.assertEqual(st_rep, 201)
                replay_id = rep["replay_id"]
                self.assertLessEqual(rep["actual_seq"], seq_before_outage)
                # Replay MUST reject write mutations with 403 READ_ONLY
                st_ro, _, err_ro = client.http_req("POST", f"/api/v1/replays/{replay_id}/orders", ord_body, headers=op_hdr)
                self.assertEqual(st_ro, 403)
                self.assertEqual(err_ro["code"], "READ_ONLY")

                # 10. RUN_BUSY guard when active run is not stopped!
                st_busy, _, err_busy = client.http_req(
                    "POST", "/api/v1/runs",
                    {"scenario": "golden", "seed": 42},
                    headers=dict(op_hdr, **{"Idempotency-Key": "new-run-1"}),
                )
                self.assertEqual(st_busy, 409)
                self.assertEqual(err_busy["code"], "RUN_BUSY")

                # 11. Verify offline static UI serving & ZERO external CDN/font URLs! (T22!)
                for asset in ("/", "/styles.css", "/app.js", "/charts.js", "/ws_client.js", "/format.js"):
                    st_a, _, content = client.http_req("GET", asset)
                    self.assertEqual(st_a, 200, f"Asset {asset} failed")
                    self.assertNotRegex(content, re.compile(r"https?://"), f"External URL found in offline asset {asset}!")
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
