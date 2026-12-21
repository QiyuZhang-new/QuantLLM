"""Exact integer IC metering, external cost computation, and UTC-minute RPM/TPM/inflight tracking (§7.5)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple


def ceil_div(a: int, b: int) -> int:
    assert a >= 0 and b > 0
    return (a + b - 1) // b


def metered_ic(uncached: int, cached: int, output: int) -> int:
    return ceil_div(10 * uncached + cached + 40 * output, 10)


def compute_worst_case_ic(
    input_upper: int,
    output_cap: int,
    bound_mode: str = "COLD",
    cached_exact: int = 0,
) -> int:
    """Compute conservative IC reservation per §7.5 & §8.1."""
    if bound_mode == "EXACT_FIXTURE":
        uncached = max(0, input_upper - cached_exact)
        return metered_ic(uncached, cached_exact, output_cap)
    # Default: all input assumed cold cache
    return metered_ic(input_upper, 0, output_cap)


@dataclass
class EndpointSpec:
    endpoint_id: str
    model: str
    source: str  # "INTERNAL" or "EXTERNAL"
    instrument_id: Optional[str] = None
    in_u_per_mtok: int = 10_000_000
    cached_u_per_mtok: int = 1_000_000
    out_u_per_mtok: int = 40_000_000
    request_u: int = 0
    quality_code_bps: int = 8000
    quality_doc_bps: int = 8000
    quality_batch_bps: int = 8000
    context_length: int = 128000
    max_completion_tokens: int = 16384
    latency_ms: int = 20000
    rpm: int = 60
    tpm: int = 120000
    max_inflight: int = 4
    cache_ttl_ms: int = 300_000
    healthy: bool = True
    quote_id: str = "q-init"
    flat_call_u: Optional[int] = None  # Optional flat per-call mock price (e.g. task_mix 10000 u)

    def quality_for_kind(self, kind: str) -> int:
        if kind == "DOC":
            return self.quality_doc_bps
        if kind == "BATCH":
            return self.quality_batch_bps
        return self.quality_code_bps


def compute_external_cost_u(uncached: int, cached: int, output: int, ep: EndpointSpec) -> int:
    """Exact integer micro-yuan external call cost with single ceiling division."""
    if ep.flat_call_u is not None:
        return int(ep.flat_call_u)
    num = uncached * ep.in_u_per_mtok + cached * ep.cached_u_per_mtok + output * ep.out_u_per_mtok
    return ep.request_u + ceil_div(num, 1_000_000)


class RateBucket:
    """Per-UTC-minute RPM/TPM + inflight concurrency limiter (§7.5)."""

    def __init__(self, rpm: int, tpm: int, max_inflight: int):
        self.rpm = int(rpm)
        self.tpm = int(tpm)
        self.max_inflight = int(max_inflight)
        self._minute_usage: Dict[int, Tuple[int, int]] = {}  # minute_idx -> (reqs, tokens)
        self.inflight = 0
        self._res_usage: Dict[str, Tuple[int, int]] = {}  # res_id -> (minute_idx, tokens)

    def _minute(self, ts_ms: int) -> int:
        return ts_ms // 60_000

    def can_acquire(self, ts_ms: int, tokens: int) -> Tuple[bool, str]:
        if self.rpm <= 0 or self.tpm <= 0 or self.max_inflight <= 0:
            return False, "RATE_LIMIT_ZERO"
        if self.inflight >= self.max_inflight:
            return False, "INFLIGHT_LIMIT"
        m = self._minute(ts_ms)
        r_used, t_used = self._minute_usage.get(m, (0, 0))
        if r_used + 1 > self.rpm:
            return False, "RPM_EXCEEDED"
        if t_used + tokens > self.tpm:
            return False, "TPM_EXCEEDED"
        return True, "OK"

    def acquire(self, res_id: str, ts_ms: int, tokens: int) -> bool:
        ok, _ = self.can_acquire(ts_ms, tokens)
        if not ok:
            return False
        m = self._minute(ts_ms)
        r_used, t_used = self._minute_usage.get(m, (0, 0))
        self._minute_usage[m] = (r_used + 1, t_used + tokens)
        self.inflight += 1
        self._res_usage[res_id] = (m, tokens)
        # Prune old minutes
        for old_m in list(self._minute_usage.keys()):
            if old_m < m - 2:
                self._minute_usage.pop(old_m, None)
        return True

    def release_undispatched(self, res_id: str) -> None:
        info = self._res_usage.pop(res_id, None)
        if info:
            m, tokens = info
            r_used, t_used = self._minute_usage.get(m, (0, 0))
            self._minute_usage[m] = (max(0, r_used - 1), max(0, t_used - tokens))
            self.inflight = max(0, self.inflight - 1)

    def release_inflight_after_receipt(self, res_id: str) -> None:
        """Per §7.5: dispatched TPM stays reserved for the UTC minute; inflight decrements on receipt."""
        if res_id in self._res_usage:
            self._res_usage.pop(res_id, None)
            self.inflight = max(0, self.inflight - 1)

    def next_available_ms(self, ts_ms: int, tokens: int) -> Optional[int]:
        if self.rpm <= 0 or self.tpm <= 0 or self.max_inflight <= 0:
            return None
        ok, reason = self.can_acquire(ts_ms, tokens)
        if ok:
            return ts_ms
        if reason in ("RPM_EXCEEDED", "TPM_EXCEEDED"):
            return ((ts_ms // 60_000) + 1) * 60_000
        return ts_ms + 1000


class RateTracker:
    """Manages separate rate buckets for every account and every endpoint."""

    def __init__(self, default_rpm: int = 60, default_tpm: int = 120000, default_inflight: int = 4):
        self.default_rpm = default_rpm
        self.default_tpm = default_tpm
        self.default_inflight = default_inflight
        self.accounts: Dict[str, RateBucket] = {}
        self.endpoints: Dict[str, RateBucket] = {}

    def account_bucket(self, account_id: str) -> RateBucket:
        b = self.accounts.get(account_id)
        if b is None:
            b = RateBucket(self.default_rpm, self.default_tpm, self.default_inflight)
            self.accounts[account_id] = b
        return b

    def endpoint_bucket(self, ep: EndpointSpec) -> RateBucket:
        b = self.endpoints.get(ep.endpoint_id)
        if b is None:
            b = RateBucket(ep.rpm, ep.tpm, ep.max_inflight)
            self.endpoints[ep.endpoint_id] = b
        else:
            b.rpm = ep.rpm
            b.tpm = ep.tpm
            b.max_inflight = ep.max_inflight
        return b

    def can_dispatch(self, account_id: str, ep: EndpointSpec, ts_ms: int, tokens: int) -> Tuple[bool, str]:
        ok_a, r_a = self.account_bucket(account_id).can_acquire(ts_ms, tokens)
        if not ok_a:
            return False, f"ACCOUNT_{r_a}"
        ok_e, r_e = self.endpoint_bucket(ep).can_acquire(ts_ms, tokens)
        if not ok_e:
            return False, f"ENDPOINT_{r_e}"
        return True, "OK"

    def acquire(self, res_id: str, account_id: str, ep: EndpointSpec, ts_ms: int, tokens: int) -> bool:
        ok, _ = self.can_dispatch(account_id, ep, ts_ms, tokens)
        if not ok:
            return False
        self.account_bucket(account_id).acquire(res_id, ts_ms, tokens)
        self.endpoint_bucket(ep).acquire(res_id, ts_ms, tokens)
        return True

    def on_receipt(self, res_id: str, account_id: str, endpoint_id: str) -> None:
        if account_id in self.accounts:
            self.accounts[account_id].release_inflight_after_receipt(res_id)
        if endpoint_id in self.endpoints:
            self.endpoints[endpoint_id].release_inflight_after_receipt(res_id)
