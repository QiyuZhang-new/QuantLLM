"""Inference Provider interface, deterministic virtual-clock MockProvider, and gated P1 LocalProvider (§7.5)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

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


class LocalProvider(Provider):
    """P1 authorized self-hosted OpenAI-compatible provider (strictly disabled by default in P0; T24)."""

    def __init__(self, enabled: bool = False, base_url: Optional[str] = None, allowed_models: Optional[set] = None):
        self.enabled = bool(enabled)
        self.base_url = base_url
        self.allowed_models = set(allowed_models or ())
        self.outbound_calls = 0

    def estimate(self, item: Dict[str, Any], ep: EndpointSpec) -> EstimateResult:
        if not self.enabled:
            raise ProviderDisabledError("LocalProvider is disabled (live_enabled=false). Zero outbound requests allowed.")
        if self.allowed_models and ep.model not in self.allowed_models:
            raise ProviderDisabledError(f"Model {ep.model!r} is not in LocalProvider whitelist.")
        inp = int(item.get("input_tokens", 600))
        out_cap = int(item.get("output_cap", 100))
        return EstimateResult(
            endpoint_id=ep.endpoint_id,
            input_upper=inp,
            output_cap=out_cap,
            worst_cost_u=compute_external_cost_u(inp, 0, out_cap, ep) if ep.source == "EXTERNAL" else 0,
            quote_id=ep.quote_id,
            healthy=True,
        )

    def build_receipt(self, request: Dict[str, Any], reservation_id: str, ep: EndpointSpec) -> Dict[str, Any]:
        if not self.enabled:
            raise ProviderDisabledError("LocalProvider is disabled (live_enabled=false). Zero outbound requests allowed.")
        if not self.base_url:
            raise ProviderDisabledError("LocalProvider base_url not configured.")
        if self.allowed_models and ep.model not in self.allowed_models:
            raise ProviderDisabledError(f"Model {ep.model!r} not whitelisted.")
        # Real HTTP call is intentionally gated behind explicit PAPER + enabled configuration
        raise ProviderDisabledError("No authorized local self-hosted model endpoint attached in offline sandbox.")
