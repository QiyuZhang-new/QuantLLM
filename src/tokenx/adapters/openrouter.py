"""P1 OpenRouter read-only endpoint normalizer and TPI fixed-workload cost index calculator (§9.3–9.4, T23)."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tokenx.config import FIXTURES_DIR

# §9.4 exact fixed workload token baskets: (uncached_input U, cache_read H, output O)
TPI_WORKLOADS: Dict[str, Tuple[int, int, int]] = {
    "ALL": (3000, 0, 1000),
    "CODE": (5000, 0, 3000),
    "REASON": (1000, 0, 4000),
    "INPUT": (9000, 0, 1000),
    "OUTPUT": (1000, 0, 9000),
    "AGENT": (1000, 8000, 1000),
}

STALE_AFTER_MS = 900_000  # 900 seconds per §9.3
TEN_12 = Decimal("1000000000000")
TEN_6 = Decimal("1000000")


@dataclass
class NormalizedQuote:
    model_id: str
    provider_name: str
    endpoint_tag: str
    quantization: Optional[str]
    in_pm: Decimal  # micro-USD per 1M prompt tokens
    out_pm: Decimal  # micro-USD per 1M completion tokens
    read_pm: Optional[Decimal]  # micro-USD per 1M cached read tokens
    write_pm: Optional[Decimal]
    request_usd_micro: Decimal
    context_length: int
    max_completion_tokens: int
    latency_last_30m: Optional[Dict[str, Any]]
    throughput_last_30m: Optional[Dict[str, Any]]
    uptime_last_30m: Optional[float]
    observed_at_ms: int
    batch_id: str
    source_kind: str = "fixture"
    cache_read_estimated: bool = False
    online: bool = True

    def is_stale(self, asof_ms: int, max_age_ms: int = STALE_AFTER_MS) -> bool:
        return (asof_ms - self.observed_at_ms) > max_age_ms

    def workload_cost_usd_micro(self, suffix: str) -> Optional[Decimal]:
        """Exact §9.4 per-request cost C in micro-USD using Decimal."""
        u, h, o = TPI_WORKLOADS[suffix]
        if u + h > self.context_length or o > self.max_completion_tokens:
            return None
        read_rate = self.read_pm if self.read_pm is not None else self.in_pm
        return self.request_usd_micro + (
            Decimal(u) * self.in_pm + Decimal(h) * read_rate + Decimal(o) * self.out_pm
        ) / TEN_6

    def to_dict(self, asof_ms: Optional[int] = None) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "provider_name": self.provider_name,
            "endpoint_tag": self.endpoint_tag,
            "quantization": self.quantization,
            "in_pm": str(self.in_pm),
            "out_pm": str(self.out_pm),
            "read_pm": str(self.read_pm) if self.read_pm is not None else None,
            "write_pm": str(self.write_pm) if self.write_pm is not None else None,
            "request_usd_micro": str(self.request_usd_micro),
            "context_length": self.context_length,
            "max_completion_tokens": self.max_completion_tokens,
            "latency_last_30m": self.latency_last_30m,
            "throughput_last_30m": self.throughput_last_30m,
            "uptime_last_30m": self.uptime_last_30m,
            "observed_at_ms": self.observed_at_ms,
            "batch_id": self.batch_id,
            "source_kind": self.source_kind,
            "cache_read_estimated": self.cache_read_estimated,
            "online": self.online,
            "stale": self.is_stale(asof_ms) if asof_ms is not None else False,
        }


def _parse_dec(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d < 0:
        return None
    return d


def _median_decimal(values: List[Decimal]) -> Decimal:
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / Decimal(2)


class OpenRouterNormalizer:
    """Normalizes OpenRouter endpoint payloads into exact Decimal micro-USD quotes with exclusion audit (§9.3)."""

    def __init__(self, source_kind: str = "fixture"):
        self.source_kind = source_kind
        # model_id -> {(provider, tag): NormalizedQuote}
        self.active_quotes: Dict[str, Dict[Tuple[str, str], NormalizedQuote]] = {}
        self.exclusions: List[Dict[str, Any]] = []
        self.errors: List[Dict[str, Any]] = []

    def normalize_model_response(
        self,
        model_id: str,
        batch_id: str,
        observed_at_ms: int,
        resp: Dict[str, Any],
    ) -> Tuple[List[NormalizedQuote], List[Dict[str, Any]]]:
        status = int(resp.get("status", 200))
        if status != 200:
            # Failure preserves previous quotes (only aging them!) per §9.3
            err = {
                "batch_id": batch_id,
                "model_id": model_id,
                "status": status,
                "observed_at_ms": observed_at_ms,
                "error": resp.get("error", f"HTTP_{status}"),
                "retry_after_s": resp.get("retry_after_s"),
            }
            self.errors.append(err)
            return list(self.active_quotes.get(model_id, {}).values()), [err]

        raw_eps = resp.get("data", {}).get("endpoints", [])
        seen_keys: Dict[Tuple[str, str], NormalizedQuote] = {}
        batch_exclusions: List[Dict[str, Any]] = []

        for idx, ep in enumerate(raw_eps):
            prov = str(ep.get("provider_name") or f"unknown-prov-{idx}")
            tag = str(ep.get("tag") or f"{prov}:{ep.get('quantization') or 'default'}")
            key = (prov, tag)
            if key in seen_keys:
                exc = {"batch_id": batch_id, "model_id": model_id, "endpoint_tag": tag, "reason": "DUPLICATE_ENDPOINT"}
                batch_exclusions.append(exc)
                self.exclusions.append(exc)
                continue

            pricing = ep.get("pricing") or {}
            if pricing.get("overrides"):
                exc = {"batch_id": batch_id, "model_id": model_id, "endpoint_tag": tag, "reason": "UNSUPPORTED_OVERRIDES"}
                batch_exclusions.append(exc)
                self.exclusions.append(exc)
                continue

            in_tok = _parse_dec(pricing.get("prompt"))
            out_tok = _parse_dec(pricing.get("completion"))
            if in_tok is None or out_tok is None:
                exc = {"batch_id": batch_id, "model_id": model_id, "endpoint_tag": tag, "reason": "MISSING_OR_INVALID_PRICE"}
                batch_exclusions.append(exc)
                self.exclusions.append(exc)
                continue

            req_raw = pricing.get("request")
            req_dec = Decimal(0) if req_raw is None else _parse_dec(req_raw)
            if req_dec is None:
                exc = {"batch_id": batch_id, "model_id": model_id, "endpoint_tag": tag, "reason": "INVALID_REQUEST_FEE"}
                batch_exclusions.append(exc)
                self.exclusions.append(exc)
                continue

            read_raw = pricing.get("input_cache_read")
            read_dec = _parse_dec(read_raw) if read_raw is not None else None
            write_raw = pricing.get("input_cache_write")
            write_dec = _parse_dec(write_raw) if write_raw is not None else None

            q = NormalizedQuote(
                model_id=model_id,
                provider_name=prov,
                endpoint_tag=tag,
                quantization=ep.get("quantization"),
                in_pm=in_tok * TEN_12,
                out_pm=out_tok * TEN_12,
                read_pm=(read_dec * TEN_12) if read_dec is not None else None,
                write_pm=(write_dec * TEN_12) if write_dec is not None else None,
                request_usd_micro=req_dec * TEN_6,
                context_length=int(ep.get("context_length") or 0),
                max_completion_tokens=int(ep.get("max_completion_tokens") or 0),
                latency_last_30m=ep.get("latency_last_30m"),
                throughput_last_30m=ep.get("throughput_last_30m"),
                uptime_last_30m=ep.get("uptime_last_30m"),
                observed_at_ms=observed_at_ms,
                batch_id=batch_id,
                source_kind=self.source_kind,
                cache_read_estimated=(read_dec is None),
                online=True,
            )
            seen_keys[key] = q

        # Successful response replaces model's active endpoint set (disappeared endpoints immediately offline!)
        self.active_quotes[model_id] = seen_keys
        return list(seen_keys.values()), batch_exclusions

    def ingest_batch(self, batch: Dict[str, Any]) -> Dict[str, Any]:
        batch_id = batch["batch_id"]
        obs_ms = int(batch["observed_at_ms"])
        accepted = []
        excluded = []
        for model_id in sorted(batch.get("models", {}).keys()):
            qs, excs = self.normalize_model_response(model_id, batch_id, obs_ms, batch["models"][model_id])
            accepted.extend(qs)
            excluded.extend(excs)
        return {"batch_id": batch_id, "observed_at_ms": obs_ms, "quotes": accepted, "exclusions": excluded}

    def all_quotes(self) -> List[NormalizedQuote]:
        out: List[NormalizedQuote] = []
        for mid in sorted(self.active_quotes.keys()):
            for k in sorted(self.active_quotes[mid].keys()):
                out.append(self.active_quotes[mid][k])
        return out


class TpiCalculator:
    """Computes TPI-ALL/CODE/REASON/INPUT/OUTPUT/AGENT and mapped contract ref_ticks (§9.4)."""

    def __init__(self, basket_version: str, basket_models: List[str], fx_virtual_yuan_per_usd: Decimal = Decimal("7")):
        self.basket_version = basket_version
        self.basket_models = sorted(basket_models)
        self.fx = Decimal(fx_virtual_yuan_per_usd)
        self.base_costs: Dict[str, Decimal] = {}  # suffix -> B(base)

    def _model_cost(self, model_id: str, suffix: str, asof_ms: int, quotes: List[NormalizedQuote]) -> Optional[Decimal]:
        by_provider: Dict[str, List[Decimal]] = {}
        for q in quotes:
            if q.model_id != model_id or not q.online or q.is_stale(asof_ms):
                continue
            c = q.workload_cost_usd_micro(suffix)
            if c is not None:
                by_provider.setdefault(q.provider_name, []).append(c)
        if not by_provider:
            return None
        prov_medians = [_median_decimal(vals) for _, vals in sorted(by_provider.items())]
        return _median_decimal(prov_medians)

    def compute_basket_cost(self, suffix: str, asof_ms: int, quotes: List[NormalizedQuote]) -> Tuple[Optional[Decimal], Dict[str, Optional[str]]]:
        per_model: Dict[str, Optional[str]] = {}
        vals: List[Decimal] = []
        for mid in self.basket_models:
            mc = self._model_cost(mid, suffix, asof_ms, quotes)
            per_model[mid] = str(mc) if mc is not None else None
            if mc is not None:
                vals.append(mc)
        if len(vals) != len(self.basket_models) or not vals:
            return None, per_model
        return sum(vals, Decimal(0)) / Decimal(len(vals)), per_model

    def set_base_from_quotes(self, asof_ms: int, quotes: List[NormalizedQuote]) -> Dict[str, Optional[str]]:
        out = {}
        for suffix in TPI_WORKLOADS:
            bc, _ = self.compute_basket_cost(suffix, asof_ms, quotes)
            if bc is not None and bc > 0:
                self.base_costs[suffix] = bc
                out[suffix] = str(bc)
            else:
                out[suffix] = None
        return out

    def compute_all_indices(self, asof_ms: int, quotes: List[NormalizedQuote]) -> Dict[str, Any]:
        values: Dict[str, Optional[str]] = {}
        components: Dict[str, Any] = {}
        for suffix in TPI_WORKLOADS:
            bc, per_model = self.compute_basket_cost(suffix, asof_ms, quotes)
            base = self.base_costs.get(suffix)
            if bc is None or base is None or base == 0:
                values[f"TPI-{suffix}"] = None
            else:
                idx = (Decimal(100) * bc / base).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                values[f"TPI-{suffix}"] = str(idx)
            components[suffix] = {
                "basket_cost_usd_micro": str(bc) if bc is not None else None,
                "base_cost_usd_micro": str(base) if base is not None else None,
                "models": per_model,
                "coverage": f"{sum(1 for v in per_model.values() if v is not None)}/{len(self.basket_models)}",
            }
        return {
            "basket_version": self.basket_version,
            "asof_ms": asof_ms,
            "values": values,
            "components": components,
        }

    def mapped_ref_ticks(self, model_id: str, asof_ms: int, quotes: List[NormalizedQuote]) -> Optional[int]:
        """§9.4 rule 3: ref_ticks = ceil(C_m * F * 1000 / (IC * 100)) using ALL workload (3000 in, 1000 out -> 7000 IC)."""
        c_m = self._model_cost(model_id, "ALL", asof_ms, quotes)
        if c_m is None:
            return None
        if c_m == 0:
            return 0
        # Standard ALL workload: U=3000, H=0, O=1000 -> metered_ic = (30000 + 40000)/10 = 7000 IC
        ic_std = Decimal(7000)
        ticks_dec = (c_m * self.fx * Decimal(1000)) / (ic_std * Decimal(100))
        return int(ticks_dec.to_integral_value(rounding=ROUND_CEILING))


def load_offline_openrouter_fixture(path: Optional[Path] = None) -> Dict[str, Any]:
    p = path or (FIXTURES_DIR / "openrouter_endpoints.json")
    return json.loads(p.read_text(encoding="utf-8"))
