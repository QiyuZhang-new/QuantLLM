"""Layered active shock controller: recomputes effective prices, health, and rates when shocks start/end (§8.5)."""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Tuple

from tokenx.execution.meter import EndpointSpec


class ShockManager:
    """Tracks active shocks by shock_id and recomputes effective instrument refs and endpoint specs cleanly."""

    def __init__(self, base_ref_ticks: Dict[str, int], base_endpoints: Dict[str, EndpointSpec]):
        self.base_ref_ticks = dict(base_ref_ticks)
        self.base_endpoints = {k: copy.deepcopy(v) for k, v in base_endpoints.items()}
        self.active_shocks: Dict[str, Dict[str, Any]] = {}
        self.effective_ref_ticks: Dict[str, int] = dict(base_ref_ticks)
        self.effective_endpoints: Dict[str, EndpointSpec] = {k: copy.deepcopy(v) for k, v in base_endpoints.items()}

    def start_shock(self, shock_id: str, kind: str, target_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.active_shocks[shock_id] = {
            "shock_id": shock_id,
            "kind": kind,
            "target_id": target_id,
            "params": dict(params),
        }
        return self.recompute()

    def end_shock(self, shock_id: str) -> Dict[str, Any]:
        self.active_shocks.pop(shock_id, None)
        return self.recompute()

    def recompute(self) -> Dict[str, Any]:
        """Recompute all effective state from base + remaining active shocks (never clobbering overlapping shocks)."""
        refs = dict(self.base_ref_ticks)
        eps = {k: copy.deepcopy(v) for k, v in self.base_endpoints.items()}

        for sid in sorted(self.active_shocks.keys()):
            s = self.active_shocks[sid]
            kind = s["kind"]
            target = s["target_id"]
            p = s["params"]

            if kind == "PRICE_CUT":
                pct = int(p.get("cut_pct", 50))
                factor_num = max(1, 100 - pct)
                if target in refs:
                    refs[target] = max(1, (refs[target] * factor_num) // 100)
                # Also update matching external endpoint pricing
                for ep in eps.values():
                    if ep.instrument_id == target or ep.endpoint_id == target or (
                        target.startswith("FAST") and ep.endpoint_id == "mock-fast"
                    ) or (
                        target.startswith("PRO") and ep.endpoint_id == "mock-pro"
                    ):
                        ep.in_u_per_mtok = max(1, (ep.in_u_per_mtok * factor_num) // 100)
                        ep.cached_u_per_mtok = max(1, (ep.cached_u_per_mtok * factor_num) // 100)
                        ep.out_u_per_mtok = max(1, (ep.out_u_per_mtok * factor_num) // 100)
                        if ep.flat_call_u is not None:
                            ep.flat_call_u = max(1, (ep.flat_call_u * factor_num) // 100)
                        ep.quote_id = f"q-shock-{sid}"

            elif kind == "OUTAGE":
                for ep in eps.values():
                    if ep.endpoint_id == target or ep.instrument_id == target:
                        ep.healthy = False

            elif kind == "RATE_LIMIT":
                reduce_pct = int(p.get("reduce_pct", 75))
                keep_num = max(0, 100 - reduce_pct)
                for ep in eps.values():
                    if ep.endpoint_id == target or ep.instrument_id == target:
                        if keep_num == 0:
                            ep.rpm = 0
                            ep.tpm = 0
                        else:
                            ep.rpm = max(1, (ep.rpm * keep_num) // 100)
                            ep.tpm = max(1000, (ep.tpm * keep_num) // 100)

            elif kind == "MODEL_LAUNCH":
                new_id = str(p.get("endpoint_id", f"ext-{sid}"))
                new_model = str(p.get("model", "next-gen-v1"))
                eps[new_id] = EndpointSpec(
                    endpoint_id=new_id,
                    model=new_model,
                    source="EXTERNAL",
                    instrument_id=None,
                    in_u_per_mtok=int(p.get("in_u_per_mtok", 15_000_000)),
                    cached_u_per_mtok=int(p.get("cached_u_per_mtok", 1_500_000)),
                    out_u_per_mtok=int(p.get("out_u_per_mtok", 60_000_000)),
                    quality_code_bps=int(p.get("quality_code_bps", 9200)),
                    latency_ms=int(p.get("latency_ms", 15000)),
                    rpm=int(p.get("rpm", 60)),
                    tpm=int(p.get("tpm", 120000)),
                    max_inflight=int(p.get("max_inflight", 4)),
                    healthy=True,
                    quote_id=f"q-launch-{sid}",
                )

        changed_refs = {iid: px for iid, px in refs.items() if self.effective_ref_ticks.get(iid) != px}
        self.effective_ref_ticks = refs
        self.effective_endpoints = eps
        return {"changed_refs": changed_refs, "endpoints": list(eps.values())}
