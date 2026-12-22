"""Strict YAML configuration loader, merger, validator, and canonical digest."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_SAFE_INT = 9_007_199_254_740_991

ROOT_DIR = Path(__file__).resolve().parents[2]
CONFIGS_DIR = ROOT_DIR / "configs"
FIXTURES_DIR = ROOT_DIR / "fixtures"

ALLOWED_TOP_KEYS = {
    "schema_version",
    "scenario",
    "seed",
    "timezone",
    "start",
    "expiry",
    "pause_at",
    "market_mode",
    "auction",
    "lot_ic",
    "tick_size_u",
    "fee_bps",
    "risk",
    "rate",
    "instruments",
    "sources",
    "competition",
    "storage",
}

ALLOWED_AUCTION_KEYS = {"daily_open", "daily_close", "fba_only_interval_ms"}
ALLOWED_RISK_KEYS = {
    "max_qty_lots",
    "max_open_orders_per_account",
    "max_price_ticks",
    "max_pending_commands",
    "max_commands_per_second",
    "max_reservations_per_account",
}
ALLOWED_RATE_KEYS = {"rpm", "tpm", "max_inflight"}
ALLOWED_INSTRUMENT_KEYS = {
    "id",
    "model",
    "ref_ticks",
    "quality_code_bps",
    "quality_doc_bps",
    "quality_batch_bps",
    "external_model",
    "context_length",
    "max_completion_tokens",
}
ALLOWED_SOURCES_KEYS = {"quote", "inference", "live_enabled"}
ALLOWED_STORAGE_KEYS = {"journal", "snapshot_every_commands"}


class ConfigError(ValueError):
    """Raised when configuration violates schema or domain rules."""


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_iso_ts_ms(ts_str: str) -> int:
    """Parse an ISO-8601 timestamp string that MUST include timezone info into UTC epoch ms."""
    if not isinstance(ts_str, str) or not ts_str.strip():
        raise ConfigError(f"Invalid timestamp string: {ts_str!r}")
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ConfigError(f"Cannot parse ISO timestamp {ts_str!r}: {exc}") from exc
    if dt.tzinfo is None:
        raise ConfigError(f"Timestamp must include timezone offset: {ts_str!r}")
    return int(round(dt.timestamp() * 1000))


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s[0] == '"':
            return json.loads(s)
        return s[1:-1]
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", s):
        return float(s)
    return s


def _split_inline_items(text: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    in_quote: Optional[str] = None
    escape = False
    for ch in text:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if in_quote:
            buf.append(ch)
            if ch == "\\" and in_quote == '"':
                escape = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in ("{", "["):
            depth += 1
            buf.append(ch)
        elif ch in ("}", "]"):
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_inline(raw: str) -> Any:
    s = raw.strip()
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        res: Dict[str, Any] = {}
        if not inner:
            return res
        for item in _split_inline_items(inner):
            if ":" not in item:
                raise ConfigError(f"Malformed inline mapping entry: {item!r}")
            k, v = item.split(":", 1)
            key = str(_parse_scalar(k))
            if key in res:
                raise ConfigError(f"Duplicate key in YAML mapping: {key!r}")
            res[key] = _parse_inline(v)
        return res
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_inline(it) for it in _split_inline_items(inner)]
    return _parse_scalar(s)


def _strip_comment(line: str) -> str:
    in_quote: Optional[str] = None
    escape = False
    for idx, ch in enumerate(line):
        if escape:
            escape = False
            continue
        if in_quote:
            if ch == "\\" and in_quote == '"':
                escape = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def parse_yaml_strict(text: str) -> Dict[str, Any]:
    """Deterministic zero-dependency strict YAML subset parser for TokenX configs."""
    lines: List[Tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))

    def parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        first_indent, first_text = lines[idx]
        if first_text.startswith("- "):
            arr: List[Any] = []
            while idx < len(lines):
                ind, txt = lines[idx]
                if ind < min_indent or not txt.startswith("- "):
                    break
                if ind != first_indent:
                    break
                rest = txt[2:].strip()
                if rest.startswith("{") or rest.startswith("["):
                    arr.append(_parse_inline(rest))
                    idx += 1
                elif ":" in rest and not rest.startswith('"') and not rest.startswith("'"):
                    k, v = rest.split(":", 1)
                    item: Dict[str, Any] = {str(_parse_scalar(k)): _parse_inline(v) if v.strip() else None}
                    idx += 1
                    if idx < len(lines) and lines[idx][0] > ind:
                        sub, idx = parse_block(idx, lines[idx][0])
                        if not isinstance(sub, dict):
                            raise ConfigError("Expected mapping inside list item")
                        for sk, sv in sub.items():
                            if sk in item:
                                raise ConfigError(f"Duplicate YAML key: {sk!r}")
                            item[sk] = sv
                    arr.append(item)
                else:
                    arr.append(_parse_inline(rest))
                    idx += 1
            return arr, idx

        mapping: Dict[str, Any] = {}
        while idx < len(lines):
            ind, txt = lines[idx]
            if ind < min_indent or ind != first_indent:
                break
            if txt.startswith("- "):
                break
            if ":" not in txt:
                raise ConfigError(f"Expected key: value at line: {txt!r}")
            k, v = txt.split(":", 1)
            key = str(_parse_scalar(k))
            if key in mapping:
                raise ConfigError(f"Duplicate YAML key: {key!r}")
            v_str = v.strip()
            idx += 1
            if v_str == "":
                if idx < len(lines) and lines[idx][0] > ind:
                    val, idx = parse_block(idx, lines[idx][0])
                    mapping[key] = val
                else:
                    mapping[key] = None
            else:
                mapping[key] = _parse_inline(v_str)
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    if not isinstance(parsed, dict):
        raise ConfigError("Top-level YAML config must be a mapping")
    return parsed


def _check_keys(obj: Dict[str, Any], allowed: set, ctx: str) -> None:
    unknown = set(obj.keys()) - allowed
    if unknown:
        raise ConfigError(f"Unknown fields in {ctx}: {sorted(unknown)}")


def _merge_configs(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Merge dicts recursively; replace lists wholesale per §3.2."""
    out = dict(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _merge_configs(out[k], v)
        else:
            out[k] = v
    return out


@dataclass(frozen=True)
class InstrumentConfig:
    id: str
    model: str
    ref_ticks: int
    quality_code_bps: int = 8000
    quality_doc_bps: int = 8000
    quality_batch_bps: int = 8000
    external_model: Optional[str] = None
    context_length: int = 128000
    max_completion_tokens: int = 16384


@dataclass(frozen=True)
class ResolvedConfig:
    schema_version: int
    scenario: str
    seed: int
    timezone: str
    start: str
    expiry: str
    start_ms: int
    expiry_ms: int
    pause_at: Optional[str]
    pause_at_ms: Optional[int]
    market_mode: str
    auction: Dict[str, Any]
    lot_ic: int
    tick_size_u: int
    fee_bps: int
    risk: Dict[str, int]
    rate: Dict[str, int]
    instruments: Tuple[InstrumentConfig, ...]
    sources: Dict[str, Any]
    storage: Dict[str, Any]
    raw: Dict[str, Any] = field(repr=False)
    digest: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.raw)


def load_yaml_file(path: Path) -> Dict[str, Any]:
    return parse_yaml_strict(path.read_text(encoding="utf-8"))


def load_contracts_catalog(path: Optional[Path] = None) -> Dict[str, Any]:
    p = path or (CONFIGS_DIR / "contracts.yaml")
    data = load_yaml_file(p)
    seen_inst = set()
    for inst in data.get("instruments", []):
        iid = inst.get("id")
        if not iid or iid in seen_inst:
            raise ConfigError(f"Duplicate or missing instrument id in contracts.yaml: {iid!r}")
        seen_inst.add(iid)
    seen_ep = set()
    for ep in data.get("external_endpoints", []):
        eid = ep.get("endpoint_id")
        if not eid or eid in seen_ep:
            raise ConfigError(f"Duplicate or missing endpoint_id in contracts.yaml: {eid!r}")
        seen_ep.add(eid)
    return data


def paper_config(models: List[str], competition=None) -> ResolvedConfig:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    expiry = (start + timedelta(days=32)).replace(day=1)
    instruments = [
        {"id": f"TX{sha256_hex(model.encode())[:10].upper()}-{start:%Y%m}",
         "model": model, "ref_ticks": 100}
        for model in models
    ]
    extra = {}
    if competition:
        if competition not in ("market-demo", "paper-market") or not 1 <= len(models) <= 4:
            raise ConfigError("竞争市场只允许 1 至 4 个授权模型")
        spec = json.loads((CONFIGS_DIR / "competition.json").read_text(encoding="utf-8"))
        spec["profile"] = competition
        if competition == "market-demo":
            spec["accounts"]["LIGHT"]["lots"] = spec["classroom"]["light_lots"]
        else:
            del spec["classroom"]
        extra["competition"] = spec
    return load_config("paper_live", override_dict={
        **extra,
        "start": start.isoformat(), "expiry": expiry.isoformat(), "instruments": instruments,
        "risk": {"max_open_orders_per_account": max(64, len(models) + 16)},
        "sources": {"live_enabled": True, "quote": "paper",
                    "inference": "模拟网关" if competition == "market-demo" else "openai-compatible"},
    })


def load_config(
    scenario: Optional[str] = None,
    seed: Optional[int] = None,
    market_mode: Optional[str] = None,
    default_path: Optional[Path] = None,
    override_dict: Optional[Dict[str, Any]] = None,
) -> ResolvedConfig:
    base_path = default_path or (CONFIGS_DIR / "default.yaml")
    merged = load_yaml_file(base_path)
    _check_keys(merged, ALLOWED_TOP_KEYS, "default.yaml")

    if scenario is not None:
        scen_path = CONFIGS_DIR / "scenarios" / f"{scenario}.yaml"
        if scen_path.exists():
            scen_data = load_yaml_file(scen_path)
            _check_keys(scen_data, ALLOWED_TOP_KEYS, scen_path.name)
            merged = _merge_configs(merged, scen_data)
        else:
            merged["scenario"] = scenario

    if override_dict:
        _check_keys(override_dict, ALLOWED_TOP_KEYS, "override")
        merged = _merge_configs(merged, override_dict)

    if seed is not None:
        merged["seed"] = int(seed)
    if market_mode is not None:
        merged["market_mode"] = str(market_mode)

    # Validate nested sections
    _check_keys(merged["auction"], ALLOWED_AUCTION_KEYS, "auction")
    _check_keys(merged["risk"], ALLOWED_RISK_KEYS, "risk")
    _check_keys(merged["rate"], ALLOWED_RATE_KEYS, "rate")
    _check_keys(merged["sources"], ALLOWED_SOURCES_KEYS, "sources")
    _check_keys(merged["storage"], ALLOWED_STORAGE_KEYS, "storage")

    if "competition" in merged:
        spec = merged["competition"]
        if (merged["scenario"] != "paper_live" or spec.get("version") != 1
                or spec.get("meter") != "meter-v1" or (merged["lot_ic"], merged["tick_size_u"]) != (1000, 100)):
            raise ConfigError("Unsupported competition scenario, version or metering rules")
        profile = spec.get("profile")
        if profile not in ("market-demo", "paper-market") or (profile == "market-demo") != ("classroom" in spec):
            raise ConfigError("Classroom order presets require market-demo")
        if spec["quote_ttl_ms"] <= 0 or spec["refresh_ms"] <= 0 or spec["maker"]["decay_days"] <= 0:
            raise ConfigError("Competition time intervals must be positive")

    if merged["schema_version"] != 1:
        raise ConfigError(f"Unsupported schema_version: {merged['schema_version']}")
    if merged["fee_bps"] != 0:
        raise ConfigError("Non-zero fee_bps is rejected in P0 until fee accounting is implemented")
    if merged["lot_ic"] <= 0 or merged["tick_size_u"] <= 0:
        raise ConfigError("lot_ic and tick_size_u must be positive integers")
    if merged["market_mode"] not in ("HYBRID", "CLOB_ONLY", "FBA_ONLY"):
        raise ConfigError(f"Invalid market_mode: {merged['market_mode']!r}")

    start_ms = parse_iso_ts_ms(merged["start"])
    expiry_ms = parse_iso_ts_ms(merged["expiry"])
    if expiry_ms <= start_ms:
        raise ConfigError("expiry must be strictly after start")
    pause_at = merged.get("pause_at")
    pause_at_ms = parse_iso_ts_ms(pause_at) if pause_at else None

    # Merge contract metadata defaults when available
    catalog_by_id: Dict[str, Dict[str, Any]] = {}
    contracts_path = CONFIGS_DIR / "contracts.yaml"
    if contracts_path.exists():
        cat = load_contracts_catalog(contracts_path)
        for item in cat.get("instruments", []):
            catalog_by_id[item["id"]] = item

    seen_ids = set()
    instruments: List[InstrumentConfig] = []
    if not merged.get("instruments"):
        raise ConfigError("At least one instrument must be configured")
    for raw_inst in merged["instruments"]:
        _check_keys(raw_inst, ALLOWED_INSTRUMENT_KEYS, "instruments[]")
        iid = raw_inst.get("id")
        if not isinstance(iid, str) or not iid:
            raise ConfigError("Instrument missing valid id")
        if iid in seen_ids:
            raise ConfigError(f"Duplicate instrument id: {iid!r}")
        seen_ids.add(iid)
        cat_meta = catalog_by_id.get(iid, {})
        ref_ticks = int(raw_inst["ref_ticks"])
        if ref_ticks < 0 or ref_ticks > int(merged["risk"]["max_price_ticks"]):
            raise ConfigError(f"Invalid ref_ticks for {iid}: {ref_ticks}")
        instruments.append(
            InstrumentConfig(
                id=iid,
                model=str(raw_inst["model"]),
                ref_ticks=ref_ticks,
                quality_code_bps=int(raw_inst.get("quality_code_bps", cat_meta.get("quality_code_bps", 8000))),
                quality_doc_bps=int(raw_inst.get("quality_doc_bps", cat_meta.get("quality_doc_bps", 8000))),
                quality_batch_bps=int(raw_inst.get("quality_batch_bps", cat_meta.get("quality_batch_bps", 8000))),
                external_model=raw_inst.get("external_model", cat_meta.get("external_model")),
                context_length=int(raw_inst.get("context_length", cat_meta.get("context_length", 128000))),
                max_completion_tokens=int(
                    raw_inst.get("max_completion_tokens", cat_meta.get("max_completion_tokens", 16384))
                ),
            )
        )

    digest = sha256_hex(canonical_json(merged).encode("utf-8"))
    return ResolvedConfig(
        schema_version=int(merged["schema_version"]),
        scenario=str(merged["scenario"]),
        seed=int(merged["seed"]),
        timezone=str(merged["timezone"]),
        start=str(merged["start"]),
        expiry=str(merged["expiry"]),
        start_ms=start_ms,
        expiry_ms=expiry_ms,
        pause_at=pause_at,
        pause_at_ms=pause_at_ms,
        market_mode=str(merged["market_mode"]),
        auction=dict(merged["auction"]),
        lot_ic=int(merged["lot_ic"]),
        tick_size_u=int(merged["tick_size_u"]),
        fee_bps=int(merged["fee_bps"]),
        risk={k: int(v) for k, v in merged["risk"].items()},
        rate={k: int(v) for k, v in merged["rate"].items()},
        instruments=tuple(instruments),
        sources=dict(merged["sources"]),
        storage=dict(merged["storage"]),
        raw=merged,
        digest=digest,
    )
