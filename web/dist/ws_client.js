/**
 * Strict §12.3 WebSocket client:
 * 1. Connect WS -> send subscribe -> buffer batches during snapshot fetch -> fetch REST snapshot?cut_seq=...
 * 2. Drop batches with last_seq <= local_seq; require prev_seq == local_seq; resync on gap or SNAPSHOT_GONE.
 * 3. Connection generation counter ignores stale callbacks/responses after reconnect or run switch.
 */

export class TokenXWsClient {
  constructor({ onStatus, onSnapshot, onBatch, fetchSnapshot }) {
    this.onStatus = onStatus;
    this.onSnapshot = onSnapshot;
    this.onBatch = onBatch;
    this.fetchSnapshot = fetchSnapshot;
    this.ws = null;
    this.gen = 0;
    this.localSeq = 0;
    this.synced = false;
    this.buffer = [];
    this.reconnectTimer = null;
    this.runId = null;
    this.subParams = null;
  }

  connect(runId, subParams) {
    this.disconnect();
    this.runId = runId;
    this.subParams = subParams;
    const myGen = ++this.gen;
    this.synced = false;
    this.buffer = [];
    this.localSeq = 0;
    this.onStatus("sync", "正在连接 WS...");

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/api/v1/ws/runs/${encodeURIComponent(runId)}`;
    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => {
      if (myGen !== this.gen) return;
      this.onStatus("sync", "同步快照...");
      ws.send(JSON.stringify({
        op: "subscribe",
        instruments: subParams.instruments || [],
        channels: subParams.channels || ["book", "trades", "orders", "balances", "tasks", "clock", "shocks"],
        depth: subParams.depth || 10,
        account_id: subParams.account_id || undefined,
      }));
    };

    ws.onmessage = async (ev) => {
      if (myGen !== this.gen) return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }

      if (msg.op === "subscribed") {
        const cutSeq = Number(msg.cut_seq || 0);
        try {
          const snap = await this.fetchSnapshot(runId, cutSeq, subParams);
          if (myGen !== this.gen) return;
          this.localSeq = Number(snap.last_seq || 0);
          this.synced = true;
          this.onSnapshot(snap);
          this.onStatus("ok", "已实时同步");

          // Drain buffered batches strictly in order
          const pending = this.buffer;
          this.buffer = [];
          for (const b of pending) {
            if (!this._applyBatchOrResync(b, myGen)) return;
          }
        } catch (err) {
          if (myGen !== this.gen) return;
          this.onStatus("sync", "快照过期，重新同步...");
          this.connect(this.runId, this.subParams);
        }
        return;
      }

      if (msg.op === "resync_required") {
        this.onStatus("sync", "背压重同步...");
        this.connect(this.runId, this.subParams);
        return;
      }

      if (msg.op === "batch") {
        if (!this.synced) {
          this.buffer.push(msg);
          if (this.buffer.length > 256) {
            this.connect(this.runId, this.subParams);
          }
          return;
        }
        this._applyBatchOrResync(msg, myGen);
      }
    };

    ws.onclose = () => {
      if (myGen !== this.gen) return;
      this.synced = false;
      this.onStatus("err", "连接断开，准备重连");
      this.reconnectTimer = setTimeout(() => {
        if (myGen === this.gen && this.runId) {
          this.connect(this.runId, this.subParams);
        }
      }, 2000);
    };

    ws.onerror = () => {
      if (myGen !== this.gen) return;
      this.onStatus("err", "WS 错误");
    };
  }

  _applyBatchOrResync(batch, myGen) {
    if (myGen !== this.gen) return false;
    const bLast = Number(batch.last_seq || 0);
    const bPrev = Number(batch.prev_seq || 0);
    if (bLast <= this.localSeq) {
      return true; // Duplicate or stale batch safely ignored
    }
    if (bPrev !== this.localSeq) {
      // Gap detected -> full resync (§12.3 rule 2)
      this.onStatus("sync", `序号缺口 (${this.localSeq}→${bPrev}) 重同步...`);
      this.connect(this.runId, this.subParams);
      return false;
    }
    this.localSeq = bLast;
    this.onBatch(batch);
    return true;
  }

  disconnect() {
    this.gen++;
    this.synced = false;
    this.buffer = [];
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws) {
      try { this.ws.close(); } catch {}
      this.ws = null;
    }
  }
}
