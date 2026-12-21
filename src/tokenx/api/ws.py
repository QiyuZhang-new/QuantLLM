"""Pure-stdlib RFC 6455 WebSocket handler with cut_seq snapshot pinning, RBAC filtering, and backpressure (§10.4)."""
from __future__ import annotations

import base64
import hashlib
import json
import queue
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from tokenx.api.auth import SessionInfo
from tokenx.runtime.sequencer import RunRuntime

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_QUEUE_BATCHES = 256
MAX_QUEUE_BYTES = 4 * 1024 * 1024  # 4 MiB

PUBLIC_CHANNELS = {"book", "trades", "clock", "shocks", "quotes", "indices"}
PRIVATE_CHANNELS = {"orders", "balances", "tasks", "decisions", "ledger"}


def compute_ws_accept(ws_key: str) -> str:
    sha = hashlib.sha1((ws_key.strip() + WS_MAGIC).encode("ascii")).digest()
    return base64.b64encode(sha).decode("ascii")


def encode_ws_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """Encode an unmasked server-to-client RFC 6455 frame."""
    fin_op = 0x80 | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", fin_op, n)
    elif n < 65536:
        header = struct.pack("!BBH", fin_op, 126, n)
    else:
        header = struct.pack("!BBQ", fin_op, 127, n)
    return header + payload


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_ws_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    """Read one RFC 6455 frame from client socket; returns (opcode, unmasked_payload) or None on EOF."""
    hdr = _recv_exact(sock, 2)
    if not hdr:
        return None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if not ext:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if not ext:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > 2 * 1024 * 1024:
        return None
    mask_key = _recv_exact(sock, 4) if masked else b""
    if masked and mask_key is None:
        return None
    data = _recv_exact(sock, length) if length > 0 else b""
    if data is None:
        return None
    if masked and mask_key:
        data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
    return opcode, data


def filter_event_for_session(
    ev: Dict[str, Any],
    session: SessionInfo,
    channels: Set[str],
    instruments: Set[str],
    target_account: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Apply strict RBAC & subscription scoping so observers never see private events (§10.1, T19)."""
    kind = ev["kind"]
    p = ev.get("payload") or json.loads(ev["payload_json"])

    # Public events
    if kind == "BookDelta":
        if "book" not in channels:
            return None
        if instruments and p.get("instrument_id") not in instruments:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind == "TradeExecuted":
        if "trades" not in channels:
            return None
        if instruments and p.get("instrument_id") not in instruments:
            return None
        # Strip private account IDs for observer! (§10.1)
        if session.role == "observer":
            pub_p = {
                "trade_id": p["trade_id"],
                "instrument_id": p["instrument_id"],
                "px_ticks": p["px_ticks"],
                "qty_lots": p["qty_lots"],
                "turnover_u": p["turnover_u"],
                "aggressor": p["aggressor"],
                "auction_id": p.get("auction_id"),
            }
            return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": pub_p}
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind in ("AuctionCleared", "PhaseChanged", "InstrumentExpired"):
        if "book" not in channels and "clock" not in channels:
            return None
        if instruments and p.get("instrument_id") and p.get("instrument_id") not in instruments:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind in ("QuoteUpdated", "ShockStarted", "ShockEnded"):
        if "shocks" not in channels and "quotes" not in channels and "book" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    # Private events: strictly forbidden for observer!
    if session.role == "observer":
        return None

    acct = p.get("account_id") or p.get("owner")
    if session.role == "trader":
        if acct and acct != session.bound_account_id:
            return None
    elif session.role == "operator" and target_account:
        if acct and acct != target_account:
            return None

    if kind in ("OrderAccepted", "OrderUpdated", "OrderCancelled"):
        if "orders" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind == "BalanceChanged":
        if "balances" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind == "LedgerPosted":
        if "ledger" not in channels and "balances" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind in ("TaskCreated", "TaskUpdated", "PlanSelected", "CallReserved", "CallDispatched", "CallSettled", "CallReleased", "ReconciliationNeeded"):
        if "tasks" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    if kind == "DecisionRecorded":
        if "decisions" not in channels and "tasks" not in channels:
            return None
        return {"v": 1, "seq": ev["seq"], "cmd_seq": ev["cmd_seq"], "ts_ms": ev["ts_ms"], "kind": kind, "payload": p}

    return None


def serve_websocket(
    sock: socket.socket,
    rt: RunRuntime,
    session: SessionInfo,
    ws_key: str,
) -> None:
    """Upgrade HTTP socket to WebSocket and stream scoped committed batches until disconnect."""
    accept = compute_ws_accept(ws_key)
    handshake = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    ).encode("ascii")
    sock.sendall(handshake)

    send_lock = threading.Lock()
    closed = threading.Event()
    sub_lock = threading.Lock()
    subscribed = False
    sub_channels: Set[str] = set()
    sub_instruments: Set[str] = set()
    sub_account: Optional[str] = session.bound_account_id
    pending_events: List[Dict[str, Any]] = []
    pending_bytes = 0
    pending_batches = 0
    last_sent_seq = 0
    last_pong_time = time.monotonic()

    def send_json(obj: Dict[str, Any]) -> bool:
        try:
            raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            frame = encode_ws_frame(raw, 0x1)
            with send_lock:
                sock.sendall(frame)
            return True
        except OSError:
            closed.set()
            return False

    def on_events(events: List[Dict[str, Any]]) -> None:
        nonlocal pending_bytes, pending_batches
        if closed.is_set():
            return
        with sub_lock:
            if not subscribed:
                return
            est_size = sum(len(e.get("payload_json", "")) + 64 for e in events)
            if pending_batches >= MAX_QUEUE_BATCHES or (pending_bytes + est_size) > MAX_QUEUE_BYTES:
                rt.projection.record_ws_resync()
                send_json({"op": "resync_required", "reason": "BACKPRESSURE"})
                closed.set()
                return
            pending_events.extend(events)
            pending_bytes += est_size
            pending_batches += 1

    rt.add_subscriber(on_events)

    def flusher() -> None:
        nonlocal pending_events, pending_bytes, pending_batches, last_sent_seq
        last_ping = time.monotonic()
        while not closed.is_set():
            time.sleep(0.06)
            now = time.monotonic()
            if now - last_pong_time > 45.0:
                closed.set()
                break
            if now - last_ping >= 15.0:
                last_ping = now
                try:
                    with send_lock:
                        sock.sendall(encode_ws_frame(b"ping", 0x9))
                except OSError:
                    closed.set()
                    break

            batch_evs: List[Dict[str, Any]] = []
            prev = 0
            cur_last = 0
            with sub_lock:
                if not subscribed or not pending_events:
                    continue
                raw_evs = pending_events
                pending_events = []
                pending_bytes = 0
                pending_batches = 0
                prev = last_sent_seq
                # Only process events strictly newer than last_sent_seq
                newer = [e for e in raw_evs if int(e["seq"]) > prev]
                if not newer:
                    continue
                cur_last = int(newer[-1]["seq"])
                last_sent_seq = cur_last
                chs = set(sub_channels)
                insts = set(sub_instruments)
                acct = sub_account

            for ev in newer:
                fev = filter_event_for_session(ev, session, chs, insts, acct)
                if fev is not None:
                    batch_evs.append(fev)

            if batch_evs or cur_last > prev:
                send_json({
                    "op": "batch",
                    "run_id": rt.run_id,
                    "prev_seq": prev,
                    "last_seq": cur_last,
                    "ts_ms": rt.queue.now_ms,
                    "events": batch_evs,
                })

    flush_thread = threading.Thread(target=flusher, daemon=True)
    flush_thread.start()

    try:
        sock.settimeout(1.0)
        while not closed.is_set():
            try:
                frame = read_ws_frame(sock)
            except socket.timeout:
                continue
            except OSError:
                break
            if frame is None:
                break
            opcode, data = frame
            if opcode == 0x8:  # Close
                try:
                    with send_lock:
                        sock.sendall(encode_ws_frame(b"", 0x8))
                except OSError:
                    pass
                break
            elif opcode == 0x9:  # Ping -> Pong
                last_pong_time = time.monotonic()
                try:
                    with send_lock:
                        sock.sendall(encode_ws_frame(data, 0xA))
                except OSError:
                    break
            elif opcode == 0xA:  # Pong
                last_pong_time = time.monotonic()
            elif opcode == 0x1:  # Text JSON command
                last_pong_time = time.monotonic()
                try:
                    msg = json.loads(data.decode("utf-8"))
                except Exception:
                    send_json({"op": "error", "code": "BAD_JSON"})
                    continue
                op = msg.get("op")
                if op == "ping":
                    send_json({"op": "pong", "ts_ms": rt.queue.now_ms})
                elif op == "subscribe":
                    req_ch = set(msg.get("channels") or ["book", "trades", "clock"])
                    if session.role == "observer":
                        allowed_ch = req_ch & PUBLIC_CHANNELS
                    else:
                        allowed_ch = req_ch & (PUBLIC_CHANNELS | PRIVATE_CHANNELS)
                    req_insts = set(msg.get("instruments") or [])
                    req_acct = msg.get("account_id")
                    if session.role == "trader":
                        eff_acct = session.bound_account_id
                    elif session.role == "operator":
                        eff_acct = req_acct or session.bound_account_id
                    else:
                        eff_acct = None

                    # Atomically pin snapshot at cut_seq AND initialize subscriber watermark! (§10.4)
                    with sub_lock:
                        cut_seq = rt.projection.pin_snapshot(ttl_sec=10.0)
                        sub_channels = allowed_ch
                        sub_instruments = req_insts
                        sub_account = eff_acct
                        last_sent_seq = cut_seq
                        pending_events = []
                        pending_bytes = 0
                        pending_batches = 0
                        subscribed = True

                    send_json({
                        "op": "subscribed",
                        "run_id": rt.run_id,
                        "cut_seq": cut_seq,
                        "role": session.role,
                        "account_id": eff_acct,
                        "channels": sorted(allowed_ch),
                        "instruments": sorted(req_insts),
                    })
    finally:
        closed.set()
        rt.remove_subscriber(on_events)
        flush_thread.join(timeout=1.0)
