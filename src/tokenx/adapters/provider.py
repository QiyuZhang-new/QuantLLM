"""Deterministic simulation and gated OpenAI-compatible delivery (§7.5)."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Dict

from tokenx.adapters import gateway
from tokenx.execution.meter import EndpointSpec, compute_external_cost_u


class ProviderDisabledError(RuntimeError):
    """Raised when live/local real inference is attempted while disabled."""


@dataclass
class EstimateResult:
    endpoint_id: str
    input_upper: int
    output_cap: int
    worst_cost_u: int
    quote_id: str
    healthy: bool


class Provider:
    """Normalized inference provider contract (§7.5)."""

    def estimate(self, item: Dict[str, Any], ep: EndpointSpec) -> EstimateResult:
        raise NotImplementedError

    def build_receipt(self, request: Dict[str, Any], reservation_id: str, ep: EndpointSpec) -> Dict[str, Any]:
        raise NotImplementedError


class MockProvider(Provider):
    """Offline deterministic virtual-clock inference provider supporting fault injection."""

    def __init__(self):
        self.fault_overrides: Dict[str, Dict[str, Any]] = {}  # reservation_id or endpoint_id -> fault spec
        self.invoke_count = 0

    def inject_fault(self, key: str, fault: Dict[str, Any]) -> None:
        """Inject offline fault: {'kind': 'not_executed'|'unknown_timeout'|'over_usage'|'duplicate', ...}."""
        self.fault_overrides[key] = dict(fault)

    def clear_fault(self, key: str) -> None:
        self.fault_overrides.pop(key, None)

    def estimate(self, item: Dict[str, Any], ep: EndpointSpec) -> EstimateResult:
        inp = int(item.get("input_tokens", 600))
        out_cap = int(item.get("output_cap", 100))
        worst_u = compute_external_cost_u(inp, 0, out_cap, ep) if ep.source == "EXTERNAL" else 0
        return EstimateResult(
            endpoint_id=ep.endpoint_id,
            input_upper=inp,
            output_cap=out_cap,
            worst_cost_u=worst_u,
            quote_id=ep.quote_id,
            healthy=ep.healthy,
        )

    def build_receipt(self, request: Dict[str, Any], reservation_id: str, ep: EndpointSpec) -> Dict[str, Any]:
        """Deterministically produce normalized receipt scheduled on the virtual clock (never calls time.sleep)."""
        self.invoke_count += 1
        fault = self.fault_overrides.get(reservation_id) or self.fault_overrides.get(ep.endpoint_id)
        item = request.get("item", {})
        attempt = int(request.get("attempt", 1))
        receipt_id = f"rcpt-{reservation_id}-a{attempt}"

        if fault:
            fk = fault.get("kind")
            if fk == "not_executed":
                return {
                    "ok": False,
                    "not_executed": True,
                    "unknown_outcome": False,
                    "receipt_id": receipt_id,
                    "reason": fault.get("reason", "ENDPOINT_OFFLINE"),
                    "latency_ms": int(fault.get("latency_ms", 100)),
                }
            if fk == "unknown_timeout":
                return {
                    "ok": False,
                    "not_executed": False,
                    "unknown_outcome": True,
                    "receipt_id": receipt_id,
                    "reason": fault.get("reason", "NETWORK_TIMEOUT_UNKNOWN"),
                    "latency_ms": int(fault.get("latency_ms", ep.latency_ms)),
                }
            if fk == "over_usage":
                extra_in = int(fault.get("extra_input", 2000))
                total_in = int(item.get("input_tokens", 600)) + extra_in
                out_tok = int(item.get("output_tokens", item.get("output_cap", 100)))
                return {
                    "ok": True,
                    "receipt_id": receipt_id,
                    "endpoint_id": ep.endpoint_id,
                    "attempt": attempt,
                    "total_input": total_in,
                    "cached_input": 0,
                    "output_tokens": out_tok,
                    "actual_u": compute_external_cost_u(total_in, 0, out_tok, ep) if ep.source == "EXTERNAL" else 0,
                    "passed": True,
                    "latency_ms": int(item.get("latency_ms", ep.latency_ms)),
                }

        total_in = int(item.get("input_tokens", 600))
        cached_in = int(item.get("cached_tokens", 0))
        if request.get("warm_cache") and cached_in == 0:
            cached_in = total_in
        cached_in = min(cached_in, total_in)
        uncached_in = total_in - cached_in
        out_tok = int(item.get("output_tokens", item.get("output_cap", 100)))
        actual_u = compute_external_cost_u(uncached_in, cached_in, out_tok, ep) if ep.source == "EXTERNAL" else 0
        passed = bool(item.get("pass_pro", True)) if "pro" in ep.model else bool(item.get("pass_fast", True))
        return {
            "ok": True,
            "receipt_id": receipt_id,
            "endpoint_id": ep.endpoint_id,
            "attempt": attempt,
            "total_input": total_in,
            "cached_input": cached_in,
            "output_tokens": out_tok,
            "actual_u": actual_u,
            "passed": passed,
            "latency_ms": int(item.get("latency_ms", ep.latency_ms)),
            "duplicate": bool(fault and fault.get("kind") == "duplicate"),
        }


PREFERRED = ("qoder/deepseek-v4-flash", "qoder/qwen3.8-flash")


def _counter(value):
    if type(value) is not int or not 0 <= value <= 1_000_000_000:
        raise ValueError("BAD_USAGE")
    return value


def normalize_usage(usage):
    """Only reported inclusive input counts. A missing cache breakdown earns no discount."""
    if not isinstance(usage, dict):
        raise ValueError("MISSING_USAGE")
    if usage.get("estimated", False) is not False:
        raise ValueError("ESTIMATED_USAGE")
    inp = _counter(usage.get("prompt_tokens", usage.get("input_tokens")))
    out = _counter(usage.get("completion_tokens", usage.get("output_tokens")))
    if _counter(usage.get("input_tokens", inp)) != inp or _counter(usage.get("output_tokens", out)) != out:
        raise ValueError("BAD_USAGE")
    if inp == 0 or out == 0 or _counter(usage.get("total_tokens", inp + out)) != inp + out:
        raise ValueError("BAD_USAGE")
    cached = []
    for name in ("prompt_tokens_details", "input_tokens_details"):
        detail = usage.get(name)
        if detail is not None:
            if not isinstance(detail, dict):
                raise ValueError("BAD_USAGE")
            if "cached_tokens" in detail:
                cached.append(_counter(detail["cached_tokens"]))
    for name in ("cached_tokens", "prompt_cache_hit_tokens", "cache_read_input_tokens", "cache_read_tokens"):
        if name in usage:
            cached.append(_counter(usage[name]))
    if "prompt_cache_miss_tokens" in usage:
        cached.append(inp - _counter(usage["prompt_cache_miss_tokens"]))
    if len(set(cached)) > 1 or (cached and not 0 <= cached[0] <= inp):
        raise ValueError("BAD_USAGE")
    if "prompt_tokens" not in usage and "input_tokens_details" not in usage and (
        "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage
    ):
        raise ValueError("AMBIGUOUS_INPUT")
    return {"total_input": inp, "cached_input": cached[0] if cached else 0,
            "cache_reported": bool(cached), "output_tokens": out}


class OpenAICompatibleProvider(Provider):
    """Trusted server configuration only. Exactly one non-streaming POST per dispatch."""

    simulated = False

    def __init__(self, enabled=False, base_url=None, allowed_models=None, *, api_key=None,
                 model_id=None, mode="SIM", timeout=60, ssh_host=None):
        self.enabled = enabled is True
        self.mode = mode
        self.base_url = (base_url or gateway.LOCAL).rstrip("/")
        self._key = api_key
        self.ssh_host = ssh_host
        try:
            self.timeout = float(timeout)
        except (TypeError, ValueError):
            raise ProviderDisabledError("INVALID_TIMEOUT") from None
        self._whitelist = set(allowed_models or ())
        self.allowed_models = set(self._whitelist)
        self.model_id = model_id
        self.outbound_calls = 0
        try:
            url = urlsplit(self.base_url)
            valid = (url.hostname and url.username is None and not url.query and not url.fragment
                     and (url.port is None or url.port > 0) and (url.scheme == "https" or
                     (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost"))))
        except ValueError:
            valid = False
        if not valid or not 0 < self.timeout <= 300:
            raise ProviderDisabledError("INVALID_CONFIGURATION")
        if ssh_host and (self.base_url != gateway.LOCAL or api_key or
                         not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", ssh_host)):
            raise ProviderDisabledError("INVALID_SSH_CONFIGURATION")

    @classmethod
    def from_env(cls, allowed_models=None):
        return cls(enabled=True, mode="PAPER", base_url=os.getenv("TOKENX_BASE_URL"),
                   allowed_models=allowed_models,
                   api_key=os.getenv("TOKENX_API_KEY"), model_id=None if allowed_models else os.getenv("TOKENX_MODEL_ID"),
                   timeout=os.getenv("TOKENX_TIMEOUT", "60"), ssh_host=os.getenv("TOKENX_SSH_HOST"))

    def _check(self, model=None):
        if not self.enabled or self.mode != "PAPER":
            raise ProviderDisabledError("LIVE_DISABLED")
        if model is not None and model not in self.allowed_models:
            raise ProviderDisabledError("MODEL_NOT_AUTHORIZED")

    def _request(self, body):
        self._check()
        self.outbound_calls += 1
        if not self.ssh_host:
            return gateway.exchange(body, self.timeout, self.base_url, self._key)
        # Only the static transport module goes in argv. The key never leaves the host.
        code = Path(gateway.__file__).read_text(encoding="utf-8")
        try:
            result = subprocess.run(
                ["ssh", "-T", "-oBatchMode=yes", "-oClearAllForwardings=yes", "-oConnectTimeout=8",
                 self.ssh_host, "python3 -I -c " + shlex.quote(code)],
                input=json.dumps({"body": body, "timeout": self.timeout}).encode(),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=self.timeout + 10, check=True)
            return json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            return {"error": "TIMEOUT"}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {"error": "SSH_UNAVAILABLE"}

    def discover(self):
        self.allowed_models.clear()
        result = self._request(None)
        if "error" in result:
            raise ProviderDisabledError(result["error"])
        ids = {m for m in result["ids"] if isinstance(m, str) and
               re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:+@-]{0,199}", m)}
        if self._whitelist:
            ids.intersection_update(self._whitelist)
        if self.model_id:
            ids.intersection_update([self.model_id])
        elif not self._whitelist:
            ids = {m for m in ids if m in PREFERRED or m.startswith(("workbuddy/", "trae/"))}
        if not ids:
            raise ProviderDisabledError("NO_MATCHING_MODELS")
        self.allowed_models = ids
        return [m for m in PREFERRED if m in ids] + sorted(ids.difference(PREFERRED))

    def estimate(self, item, ep):
        self._check(ep.model)
        # Conservative cold estimate with room for chat framing and gateway instructions.
        upper = len(item["prompt"].encode("utf-8")) + 1024
        return EstimateResult(ep.endpoint_id, upper, item["output_cap"], 0, ep.quote_id, ep.healthy)

    def build_receipt(self, request, reservation_id, ep):
        self._check(ep.model)
        if ep.source != "INTERNAL":
            raise ProviderDisabledError("INTERNAL_REQUIRED")
        data = self._request({"model": ep.model, "stream": False, "max_tokens": request["output_cap"],
                              "messages": [{"role": "user", "content": request["prompt"]}]})
        result = self._receipt(data, reservation_id)
        xid = data.get("gateway_request_id")
        if isinstance(xid, str) and re.fullmatch(r"xid-[0-9a-f]{20}", xid):
            result["gateway_request_id"] = xid
        return result

    @staticmethod
    def _receipt(data, reservation_id):
        error = data.get("error")
        if error:
            return {"ok": False, "reason": error,
                    "not_executed": error in ("HTTP_400", "HTTP_401", "HTTP_403", "HTTP_404",
                                              "HTTP_422", "HTTP_429", "LOCAL_KEY_UNAVAILABLE", "INVALID_CONFIGURATION")}
        answer = data.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            answer = ""
        try:
            usage = normalize_usage(data.get("usage"))
        except ValueError as exc:
            return {"ok": False, "reason": str(exc), "answer": answer}
        if data.get("estimated") is not False:
            return {"ok": False, "reason": "ESTIMATED_USAGE", "answer": answer}
        if not answer:
            return {"ok": False, "reason": "INVALID_RESPONSE", "usage": usage}
        return {"ok": True, "receipt_id": "rcpt-" + reservation_id, "answer": answer,
                "usage": usage, "upstream_credit": _credit(data["usage"])}


def _credit(usage):
    value = usage.get("credit")
    return value if type(value) in (int, float) and 0 <= value <= 1e15 else None


class LocalProvider(OpenAICompatibleProvider):
    """Backward-compatible name for a gated compatible endpoint."""
