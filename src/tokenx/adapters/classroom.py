"""An isolated loopback OpenAI fixture for the competition terminal."""
import json
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from tokenx.adapters.provider import OpenAICompatibleProvider


class ClassroomHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, data):
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("X-Request-ID", "demo-" + uuid4().hex)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        return self.headers.get("Authorization") == "Bearer " + self.server.token

    def do_GET(self):
        if self.path != "/v1/models" or not self._authorized():
            return self.send_error(403)
        self._send({"data": [{"id": m} for m in self.server.models]})

    def do_POST(self):
        if self.path != "/v1/chat/completions" or not self._authorized():
            return self.send_error(403)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body["model"]
        if model not in self.server.models:
            return self.send_error(404)
        self.server.calls.append(model)
        output = min(body["max_tokens"], 7)
        self._send({"model": model,
                    "choices": [{"message": {"role": "assistant", "content": f"模拟模型 {model} 已完成课堂任务。"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": output, "total_tokens": 100 + output,
                              "prompt_tokens_details": {"cached_tokens": 60}}})


@contextmanager
def classroom_gateway(models=("sim/A", "sim/B")):
    with ThreadingHTTPServer(("127.0.0.1", 0), ClassroomHandler) as server:
        server.models = models
        server.token = secrets.token_urlsafe(32)
        server.calls = []
        provider = OpenAICompatibleProvider(
            enabled=True, mode="PAPER", base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key=server.token, allowed_models=models, timeout=3)
        provider.simulated = True
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield provider, server
        finally:
            server.shutdown()
            thread.join()
