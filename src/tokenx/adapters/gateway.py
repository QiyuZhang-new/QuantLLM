"""Single HTTP exchange. Also runs standalone on the gateway host over SSH stdin."""
import hashlib
import http.client
import json
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

LOCAL = "http://127.0.0.1:8787/v1"
LIMIT = 2 * 1024 * 1024


def _interrupt(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def exchange(body, timeout, base_url=LOCAL, key=None):
    url = urlsplit(base_url)
    if not key and base_url == LOCAL:
        try:
            with open("/home/zqy/my-api/data/secrets.json", encoding="utf-8") as src:
                key = json.load(src).get("apiKey")
        except (OSError, ValueError, AttributeError):
            return {"error": "LOCAL_KEY_UNAVAILABLE"}
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable():
        return {"error": "INVALID_CONFIGURATION"}
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=timeout)
    timer = None
    trace = {}
    deadline = time.monotonic() + timeout
    try:
        conn.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"error": "TIMEOUT"}
        # The socket's own timeout is per operation. Also stop slow trickle responses.
        timer = threading.Timer(remaining, _interrupt, args=(conn.sock,))
        timer.daemon = True
        timer.start()
        path = url.path + ("/models" if body is None else "/chat/completions")
        conn.request("GET" if body is None else "POST", path,
                     body=None if body is None else json.dumps(body).encode(),
                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = conn.getresponse()
        xid = response.getheader("X-Request-ID")
        if body is not None and xid:
            # Never persist an upstream-controlled header verbatim.
            trace["gateway_request_id"] = "xid-" + hashlib.sha256(xid.encode()).hexdigest()[:20]
        if response.status != 200:
            # Never follow redirects or forward upstream error bodies.
            return {"error": "HTTP_%d" % response.status, **trace}
        raw = response.read(LIMIT + 1)
        if time.monotonic() >= deadline:
            return {"error": "TIMEOUT", **trace}
        if len(raw) > LIMIT:
            return {"error": "RESPONSE_TOO_LARGE", **trace}
        data = json.loads(raw)
        if not isinstance(data, dict) or "error" in data:
            return {"error": "INVALID_RESPONSE", **trace}
        if body is None:
            result = {"ids": [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]}
        else:
            choice = data["choices"][0]
            result = {"answer": choice["message"]["content"], "usage": data.get("usage"),
                      "estimated": data.get("estimated", False)}
        serialized = json.dumps(result, ensure_ascii=False)
        serialized.encode("utf-8")
        if key in serialized:
            return {"error": "UNSAFE_RESPONSE"}
        return {**result, **trace}
    except (TimeoutError, socket.timeout):
        return {"error": "TIMEOUT", **trace}
    except (OSError, http.client.HTTPException):
        return {"error": "NETWORK_ERROR", **trace}
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        return {"error": "INVALID_RESPONSE", **trace}
    finally:
        if timer:
            timer.cancel()
        conn.close()


if __name__ == "__main__":
    # No command-line request data, no environment overrides or arbitrary remote destinations.
    request = json.load(sys.stdin)
    print(json.dumps(exchange(request["body"], request["timeout"])))
