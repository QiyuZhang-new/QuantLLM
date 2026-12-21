"""Immutable Strategy View & Intent protocol (§4.5)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple


@dataclass(frozen=True)
class Level:
    price_ticks: int
    qty_lots: int


@dataclass(frozen=True)
class View:
    ts_ms: int
    asof_seq: int
    account_id: str
    instrument_id: str
    phase: str  # "CLOB", "FBA", "EXPIRED"
    expiry_ms: int
    cash_free_u: int
    free_ic: int
    order_ic: int
    ref_ticks: Optional[int]
    bids: Tuple[Level, ...]  # Excluding own orders for MM view!
    asks: Tuple[Level, ...]  # Excluding own orders for MM view!
    open_orders: Tuple[Dict[str, Any], ...] = ()
    tick_size_u: int = 100
    lot_ic: int = 1000
    r_ic_per_min: int = 60_000  # Max consumable IC per minute based on rate cap


@dataclass(frozen=True)
class Intent:
    action: str  # "PLACE", "CANCEL", "REPLACE", "WAIT"
    reason_code: str
    observed_seq: int
    order_id: Optional[str] = None
    side: Optional[str] = None
    price_ticks: Optional[int] = None
    qty_lots: Optional[int] = None
    tif: Optional[str] = None
    post_only: bool = False
    task_id: Optional[str] = None
    plan_version: Optional[int] = None
    features: Dict[str, Any] = field(default_factory=dict)


class Strategy(Protocol):
    strategy_id: str
    account_id: str
    enabled: bool

    def on_event(self, view: View, event: Dict[str, Any]) -> List[Intent]: ...
    def dump_state(self) -> Dict[str, Any]: ...
    def load_state(self, state: Dict[str, Any]) -> None: ...
