"""Strict request/response validators and OpenAPI 3.1 contract generator for TokenX."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set
from tokenx.config import MAX_SAFE_INT

SCHEMA_VERSION = 1

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class ValidationError(ValueError):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status_code = status_code


def _require_dict(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise ValidationError("BAD_REQUEST", "Request body must be a JSON object.", status_code=400)
    return body


def _reject_unknown(body: Dict[str, Any], allowed: Set[str]) -> None:
    unknown = set(body.keys()) - allowed
    if unknown:
        raise ValidationError(
            "UNKNOWN_FIELDS",
            f"Unknown fields are rejected: {sorted(unknown)}",
            {"unknown_fields": sorted(unknown)},
            status_code=422,
        )


def _req_int(body: Dict[str, Any], key: str, lo: Optional[int] = None, hi: Optional[int] = None, default: Optional[int] = None) -> int:
    if key not in body or body[key] is None:
        if default is not None:
            return default
        raise ValidationError("MISSING_FIELD", f"Missing required integer field: {key}")
    val = body[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError("BAD_TYPE", f"Field '{key}' must be an integer (no floats).")
    if abs(val) > MAX_SAFE_INT:
        raise ValidationError("NUMERIC_OVERFLOW", f"Field '{key}' exceeds MAX_SAFE_INT ({MAX_SAFE_INT}).")
    if lo is not None and val < lo:
        raise ValidationError("OUT_OF_RANGE", f"Field '{key}' must be >= {lo}.", {"field": key, "min": lo, "got": val})
    if hi is not None and val > hi:
        raise ValidationError("OUT_OF_RANGE", f"Field '{key}' must be <= {hi}.", {"field": key, "max": hi, "got": val})
    return val


def _req_str(body: Dict[str, Any], key: str, default: Optional[str] = None, pattern: Optional[re.Pattern] = None) -> str:
    if key not in body or body[key] is None:
        if default is not None:
            return default
        raise ValidationError("MISSING_FIELD", f"Missing required string field: {key}")
    val = body[key]
    if not isinstance(val, str) or not val.strip():
        raise ValidationError("BAD_TYPE", f"Field '{key}' must be a non-empty string.")
    if pattern and not pattern.match(val):
        raise ValidationError("INVALID_FORMAT", f"Field '{key}' has invalid format: {val!r}")
    return val


def _req_bool(body: Dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValidationError("BAD_TYPE", f"Field '{key}' must be boolean.")
    return val


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        raise ValidationError("INVALID_RUN_ID", f"Invalid run_id: {run_id!r}", status_code=400)
    return run_id


def validate_live_request(body, confirm=False):
    d = _require_dict(body)
    fields = {"instrument_id", "prompt", "budget_u", "max_price_ticks", "output_cap", "auto_buy"}
    if confirm:
        fields.add("confirm_live")
        if d.get("confirm_live") is not True:
            raise ValidationError("CONFIRM_REQUIRED", "请明确确认真实调用。", status_code=403)
    if set(d) - fields:
        raise ValidationError("UNKNOWN_FIELDS", "Unsupported live request fields")
    return {"instrument_id": _req_str(d, "instrument_id", pattern=ENTITY_ID_RE),
            "budget_u": _req_int(d, "budget_u", 1), "max_price_ticks": _req_int(d, "max_price_ticks", 1, 100000),
            "auto_buy": _req_bool(d, "auto_buy"), **_validate_message(d)}


def _validate_message(d):
    prompt = _req_str(d, "prompt")
    try:
        size = len(prompt.encode("utf-8"))
    except UnicodeError:
        raise ValidationError("BAD_PROMPT", "Invalid UTF-8") from None
    if size > 32_768:
        raise ValidationError("BAD_PROMPT", "Prompt exceeds 32768 bytes")
    return {"prompt": prompt, "output_cap": _req_int(d, "output_cap", 1, 8192)}


def validate_comparison(body, confirm=False):
    d = _require_dict(body)
    common_keys = {"prompt", "budget_u", "max_price_ticks", "output_cap", "auto_buy"}
    allowed = common_keys | {"instrument_ids", "task_kind", "ranking", "premiums_u"}
    if confirm:
        allowed |= {"quote_id", "instrument_id", "max_cost_u", "confirm_live"}
    if set(d) - allowed:
        raise ValidationError("UNKNOWN_FIELDS", "不支持的比价参数。")
    ids = d.get("instrument_ids")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 6 or
            any(not isinstance(i, str) or not ENTITY_ID_RE.fullmatch(i) for i in ids) or len(set(ids)) != len(ids)):
        raise ValidationError("BAD_CANDIDATES", "请选择 1 至 6 个不同的模型。")
    params = validate_live_request({**{k: d[k] for k in common_keys if k in d}, "instrument_id": ids[0]})
    del params["instrument_id"]
    task = _req_str(d, "task_kind")
    ranking = _req_str(d, "ranking", default="CASH")
    if task not in ("CODE", "DOC") or ranking not in ("CASH", "PREFERENCE"):
        raise ValidationError("BAD_POLICY", "不支持的任务类型或排序方式。")
    premiums = _require_dict(d.get("premiums_u", {}))
    if set(premiums) - set(ids):
        raise ValidationError("BAD_PREFERENCE", "只能为候选模型设置偏好。")
    params.update(instrument_ids=sorted(ids), task_kind=task, ranking=ranking,
                  premiums_u={i: _req_int(premiums, i, 0, default=0) for i in ids})
    if confirm:
        if d.get("confirm_live") is not True:
            raise ValidationError("CONFIRM_REQUIRED", "请确认具体模型和金额。", status_code=403)
        params.update(quote_id=_req_str(d, "quote_id", pattern=ENTITY_ID_RE),
                      instrument_id=_req_str(d, "instrument_id", pattern=ENTITY_ID_RE),
                      max_cost_u=_req_int(d, "max_cost_u", 0))
    return params


def validate_inventory(body, confirm=False):
    d = _require_dict(body)
    names = {"instrument_id", "task_id", "p_bps", "safety_ic", "min_price_ticks",
             "max_price_ticks", "budget_u", "next_request"}
    if confirm:
        names.update(("quote_id", "sell_lots", "min_proceeds_u", "confirm_sale"))
    if set(d) - names:
        raise ValidationError("UNKNOWN_FIELDS", "不支持的库存决策字段。")
    req = {"instrument_id": _req_str(d, "instrument_id", pattern=ENTITY_ID_RE),
           "task_id": _req_str(d, "task_id", pattern=ENTITY_ID_RE),
           "p_bps": _req_int(d, "p_bps", 0, 10000), "safety_ic": _req_int(d, "safety_ic", 0),
           "min_price_ticks": _req_int(d, "min_price_ticks", 1, 100000),
           "max_price_ticks": _req_int(d, "max_price_ticks", 1, 100000),
           "budget_u": _req_int(d, "budget_u", 0)}
    if "next_request" in d:
        item = _require_dict(d["next_request"])
        if set(item) != {"prompt", "output_cap"}:
            raise ValidationError("BAD_PREVIEW", "其他请求只需消息和输出上限。")
        req["next_request"] = _validate_message(item)
    if confirm:
        if d.get("confirm_sale") is not True:
            raise ValidationError("CONFIRM_REQUIRED", "请单独确认卖出。", status_code=403)
        req.update(quote_id=_req_str(d, "quote_id", pattern=ENTITY_ID_RE),
                   sell_lots=_req_int(d, "sell_lots", 1), min_proceeds_u=_req_int(d, "min_proceeds_u", 1))
    return req


def validate_reconciliation(body):
    d = _require_dict(body)
    _reject_unknown(d, {"used_ic", "confirmed"})
    if d.get("confirmed") is not True:
        raise ValidationError("CONFIRM_REQUIRED", "Confirm verified IC before reconciling")
    return _req_int(d, "used_ic", 0)


def validate_run_request(body: Any) -> Dict[str, Any]:
    d = _require_dict(body)
    allowed = {"scenario", "seed", "mode", "market_mode", "config_version", "run_id", "pause_at"}
    _reject_unknown(d, allowed)
    scenario = _req_str(d, "scenario", default="classroom", pattern=ENTITY_ID_RE)
    if scenario == "paper_live":
        raise ValidationError("LIVE_DISABLED", "Use the local PAPER launcher", status_code=403)
    seed = _req_int(d, "seed", lo=0, hi=2**31 - 1, default=42)
    mode = _req_str(d, "mode", default="SIM")
    if mode not in ("SIM", "PAPER"):
        raise ValidationError("BAD_MODE", f"Unsupported run mode: {mode}")
    market_mode = d.get("market_mode")
    if market_mode is not None and market_mode not in ("HYBRID", "CLOB_ONLY", "FBA_ONLY"):
        raise ValidationError("BAD_MARKET_MODE", f"Invalid market_mode: {market_mode}")
    run_id = d.get("run_id")
    if run_id is not None:
        validate_run_id(run_id)
    return {
        "scenario": scenario,
        "seed": seed,
        "mode": mode,
        "market_mode": market_mode,
        "config_version": _req_int(d, "config_version", lo=1, hi=1, default=1),
        "run_id": run_id,
        "pause_at": d.get("pause_at"),
    }


def validate_control_request(body: Any) -> Dict[str, Any]:
    d = _require_dict(body)
    allowed = {"action", "speed", "target_ms", "steps"}
    _reject_unknown(d, allowed)
    action = _req_str(d, "action")
    if action not in ("START", "PAUSE", "RESUME", "STEP", "SET_SPEED", "SEEK_FORWARD", "STOP"):
        raise ValidationError("BAD_ACTION", f"Invalid control action: {action}")
    speed = d.get("speed")
    if speed is not None:
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            if speed != "max":
                raise ValidationError("BAD_SPEED", "speed must be positive number or 'max'.")
        elif speed <= 0:
            raise ValidationError("BAD_SPEED", "speed must be > 0.")
    target_ms = None
    if d.get("target_ms") is not None:
        target_ms = _req_int(d, "target_ms", lo=0)
    steps = _req_int(d, "steps", lo=1, hi=10000, default=1)
    return {"action": action, "speed": speed, "target_ms": target_ms, "steps": steps}


def validate_order_request(body: Any, allow_internal_links: bool = False) -> Dict[str, Any]:
    d = _require_dict(body)
    allowed = {
        "client_order_id",
        "instrument_id",
        "side",
        "type",
        "tif",
        "post_only",
        "price_ticks",
        "qty_lots",
        "account_id",
    }
    if allow_internal_links:
        allowed |= {"task_id", "decision_id", "plan_version"}
    _reject_unknown(d, allowed)

    client_order_id = _req_str(d, "client_order_id", pattern=ENTITY_ID_RE)
    instrument_id = _req_str(d, "instrument_id", pattern=ENTITY_ID_RE)
    side = _req_str(d, "side")
    if side not in ("BUY", "SELL"):
        raise ValidationError("BAD_SIDE", f"side must be BUY or SELL, got {side!r}")
    otype = _req_str(d, "type", default="LIMIT")
    if otype not in ("LIMIT", "MARKET"):
        raise ValidationError("BAD_TYPE", f"type must be LIMIT or MARKET, got {otype!r}")
    tif = _req_str(d, "tif", default="GTC")
    if tif not in ("GTC", "IOC", "FOK", "BATCH"):
        raise ValidationError("BAD_TIF", f"tif must be GTC/IOC/FOK/BATCH, got {tif!r}")
    post_only = _req_bool(d, "post_only", default=False)
    price_ticks = _req_int(d, "price_ticks", lo=1)
    qty_lots = _req_int(d, "qty_lots", lo=1)

    out: Dict[str, Any] = {
        "client_order_id": client_order_id,
        "instrument_id": instrument_id,
        "side": side,
        "type": otype,
        "tif": tif,
        "post_only": post_only,
        "price_ticks": price_ticks,
        "qty_lots": qty_lots,
    }
    if "account_id" in d and d["account_id"] is not None:
        out["account_id"] = _req_str(d, "account_id", pattern=ENTITY_ID_RE)
    if allow_internal_links:
        for k in ("task_id", "decision_id"):
            if d.get(k) is not None:
                out[k] = _req_str(d, k, pattern=ENTITY_ID_RE)
        if d.get("plan_version") is not None:
            out["plan_version"] = _req_int(d, "plan_version", lo=1)
    return out


def validate_replace_request(body: Any) -> Dict[str, Any]:
    return validate_order_request(body, allow_internal_links=False)


def validate_task_request(body: Any) -> Dict[str, Any]:
    d = _require_dict(body)
    allowed = {
        "client_task_id",
        "account_id",
        "kind",
        "workload_id",
        "target_count",
        "budget_u",
        "deadline_ms",
        "allowed_instruments",
        "allowed_external_models",
        "quality_min_bps",
        "allow_external",
        "allow_switch",
        "max_parallel",
        "policy",
        "max_child_lots",
        "slippage_bps",
        "max_price_ticks",
        "input_estimate",
        "output_cap",
        "session_id",
        "auto_sell_surplus",
    }
    _reject_unknown(d, allowed)

    kind = _req_str(d, "kind", default="CODE_EVAL")
    if kind not in ("CODE_EVAL", "DOC", "BATCH"):
        raise ValidationError("BAD_TASK_KIND", f"Unsupported task kind: {kind}")
    policy = _req_str(d, "policy", default="DEADLINE")
    if policy not in ("DEADLINE", "TWAP", "OPPORTUNISTIC", "QUALITY_AWARE", "VWAP"):
        raise ValidationError("BAD_POLICY", f"Unsupported execution policy: {policy}")

    ai = d.get("allowed_instruments", [])
    if not isinstance(ai, list) or not all(isinstance(x, str) and x for x in ai):
        raise ValidationError("BAD_TYPE", "allowed_instruments must be a list of strings.")
    ae = d.get("allowed_external_models", [])
    if not isinstance(ae, list) or not all(isinstance(x, str) and x for x in ae):
        raise ValidationError("BAD_TYPE", "allowed_external_models must be a list of strings.")

    out: Dict[str, Any] = {
        "client_task_id": _req_str(d, "client_task_id", pattern=ENTITY_ID_RE),
        "kind": kind,
        "workload_id": _req_str(d, "workload_id", default="classroom-code-100", pattern=ENTITY_ID_RE),
        "target_count": _req_int(d, "target_count", lo=1, hi=10000),
        "budget_u": _req_int(d, "budget_u", lo=1),
        "deadline_ms": _req_int(d, "deadline_ms", lo=1),
        "allowed_instruments": ai,
        "allowed_external_models": ae,
        "quality_min_bps": _req_int(d, "quality_min_bps", lo=0, hi=10000, default=7800),
        "allow_external": _req_bool(d, "allow_external", default=False),
        "allow_switch": _req_bool(d, "allow_switch", default=False),
        "max_parallel": _req_int(d, "max_parallel", lo=1, hi=64, default=2),
        "policy": policy,
        "max_child_lots": _req_int(d, "max_child_lots", lo=1, hi=100, default=5),
        "slippage_bps": _req_int(d, "slippage_bps", lo=0, hi=5000, default=200),
        "auto_sell_surplus": _req_bool(d, "auto_sell_surplus", default=False),
    }
    if d.get("account_id") is not None:
        out["account_id"] = _req_str(d, "account_id", pattern=ENTITY_ID_RE)
    if d.get("max_price_ticks") is not None:
        out["max_price_ticks"] = _req_int(d, "max_price_ticks", lo=1)
    if d.get("input_estimate") is not None:
        out["input_estimate"] = _req_int(d, "input_estimate", lo=0)
    if d.get("output_cap") is not None:
        out["output_cap"] = _req_int(d, "output_cap", lo=0)
    if d.get("session_id") is not None:
        out["session_id"] = _req_str(d, "session_id", pattern=ENTITY_ID_RE)
    return out


def validate_shock_request(body: Any) -> Dict[str, Any]:
    d = _require_dict(body)
    allowed = {"shock_id", "kind", "target_id", "effective_ms", "duration_ms", "params"}
    _reject_unknown(d, allowed)
    kind = _req_str(d, "kind")
    if kind not in ("PRICE_CUT", "OUTAGE", "DEADLINE_RUSH", "RATE_LIMIT", "WHALE_SWEEP", "MODEL_LAUNCH"):
        raise ValidationError("BAD_SHOCK_KIND", f"Unsupported shock kind: {kind}")
    params = d.get("params", {})
    if not isinstance(params, dict):
        raise ValidationError("BAD_TYPE", "params must be an object.")
    out: Dict[str, Any] = {
        "shock_id": _req_str(d, "shock_id", pattern=ENTITY_ID_RE),
        "kind": kind,
        "target_id": _req_str(d, "target_id", default="FAST-202612", pattern=ENTITY_ID_RE),
        "effective_ms": _req_int(d, "effective_ms", lo=0, default=0),
        "params": params,
    }
    if d.get("duration_ms") is not None:
        out["duration_ms"] = _req_int(d, "duration_ms", lo=1)
    return out


def build_openapi_spec() -> Dict[str, Any]:
    """Export OpenAPI 3.1 contract matching §10.2 and §10.3."""
    string = {"type": "string"}
    integer = {"type": "integer"}
    maybe_amount = {"type": ["integer", "null"]}
    fields = {
        "prompt": {"type": "string", "writeOnly": True, "description": "1–32768 bytes UTF-8"},
        "instrument_ids": {"type": "array", "items": string, "minItems": 1, "maxItems": 6, "uniqueItems": True},
        "budget_u": {"type": "integer", "minimum": 1, "maximum": MAX_SAFE_INT},
        "max_price_ticks": {"type": "integer", "minimum": 1, "maximum": 100000},
        "output_cap": {"type": "integer", "minimum": 1, "maximum": 8192},
        "task_kind": {"enum": ["CODE", "DOC"]},
        "auto_buy": {"type": "boolean", "default": False},
        "ranking": {"enum": ["CASH", "PREFERENCE"], "default": "CASH"},
        "premiums_u": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}},
    }
    required = ["prompt", "instrument_ids", "budget_u", "max_price_ticks", "output_cap", "task_kind"]
    confirmation = {"quote_id": string, "instrument_id": string, "confirm_live": {"const": True},
                    "max_cost_u": {"type": "integer", "minimum": 0}}
    inventory = {
        "task_id": string, "instrument_id": string,
        "p_bps": {"type": "integer", "minimum": 0, "maximum": 10000},
        "safety_ic": {"type": "integer", "minimum": 0, "maximum": MAX_SAFE_INT},
        "min_price_ticks": fields["max_price_ticks"], "max_price_ticks": fields["max_price_ticks"],
        "budget_u": {"type": "integer", "minimum": 0, "maximum": MAX_SAFE_INT},
        "next_request": {"type": "object", "additionalProperties": False, "required": ["prompt", "output_cap"],
                         "properties": {k: fields[k] for k in ("prompt", "output_cap")}}}
    inventory_fields = [name for name in inventory if name != "next_request"]
    sale = {"confirm_sale": {"const": True}, "quote_id": string,
            "sell_lots": {"type": "integer", "minimum": 1},
            "min_proceeds_u": {"type": "integer", "minimum": 1, "description": "Exact proceeds of selected plan"}}

    def content(name):
        return {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/" + name}}}}

    def live_post(summary, schema, responses):
        return {"post": {"summary": summary, "parameters": [
            {"in": "path", "name": "run_id", "required": True, "schema": string},
            {"in": "header", "name": "Idempotency-Key", "required": True, "schema": string}],
            "requestBody": {"required": True, **content(schema)}, "responses": responses}}

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "TokenX Exchange & Quantitative Execution API",
            "version": "1.0.0",
            "description": "Time-bounded LLM inference credit exchange, double-entry clearing ledger, task execution agent, and deterministic replay API.",
        },
        "servers": [{"url": "/api/v1"}],
        "paths": {
            "/health": {"get": {"summary": "Liveness check", "responses": {"200": {"description": "OK"}}}},
            "/ready": {"get": {"summary": "Readiness and journal/projection watermarks", "responses": {"200": {"description": "Ready"}}}},
            "/session": {
                "post": {"summary": "Exchange local credential for HttpOnly session & CSRF token", "responses": {"200": {"description": "Session created"}}},
                "delete": {"summary": "Logout session", "responses": {"200": {"description": "Logged out"}}},
            },
            "/runs": {
                "get": {"summary": "List runs and replay ranges", "responses": {"200": {"description": "Runs list"}}},
                "post": {"summary": "Create and initialize a new SIM or PAPER run", "responses": {"201": {"description": "Run created"}}},
            },
            "/runs/{run_id}/state": {"get": {"summary": "Current virtual clock, phase, pause state, seq", "responses": {"200": {"description": "Run state"}}}},
            "/runs/{run_id}/control": {"post": {"summary": "START/PAUSE/RESUME/STEP/SET_SPEED/SEEK_FORWARD/STOP", "responses": {"200": {"description": "Updated state"}}}},
            "/runs/{run_id}/shocks": {"post": {"summary": "Inject scenario shock (SIM only)", "responses": {"201": {"description": "Shock scheduled"}}}},
            "/replays": {"post": {"summary": "Create read-only replay session from source_run_id", "responses": {"201": {"description": "Replay created"}}}},
            "/replays/{replay_id}/seek": {"post": {"summary": "Seek replay view to target_seq (command boundary)", "responses": {"200": {"description": "Replay sought"}}}},
            "/runs/{run_id}/snapshot": {"get": {"summary": "Consistent scoped snapshot pinned to cut_seq", "responses": {"200": {"description": "Snapshot"}}}},
            "/runs/{run_id}/instruments": {"get": {"summary": "List contract specifications & phases", "responses": {"200": {"description": "Instruments"}}}},
            "/runs/{run_id}/book": {"get": {"summary": "Aggregated L-depth order book & FBA indicative", "responses": {"200": {"description": "Book"}}}},
            "/runs/{run_id}/trades": {"get": {"summary": "Deduplicated trades feed", "responses": {"200": {"description": "Trades"}}}},
            "/runs/{run_id}/bars": {"get": {"summary": "OHLCV + VWAP bars (1m/5m/1h/1d Asia/Shanghai)", "responses": {"200": {"description": "Bars"}}}},
            "/runs/{run_id}/quotes": {"get": {"summary": "External provider quotes & freshness", "responses": {"200": {"description": "Quotes"}}}},
            "/runs/{run_id}/indices": {"get": {"summary": "TPI fixed-workload cost indices", "responses": {"200": {"description": "Indices"}}}},
            "/runs/{run_id}/live": {"get": {"summary": "PAPER model contracts and buyer inventory", "responses": {"200": {"description": "Market"}}}},
            "/runs/{run_id}/live/estimate": {"post": {"summary": "Preview IC and protected IOC costs", "responses": {"200": {"description": "Estimate"}}}},
            "/runs/{run_id}/live/quotes": live_post("Compare eligible models without trading or dispatching",
                "QuoteRequest", {"200": {"description": "One consistent book snapshot", **content("ModelQuote")}}),
            "/runs/{run_id}/live/confirm": live_post("Confirm the recommended model and maximum spend",
                "QuoteConfirmation", {"200": {"description": "Existing task or blocked purchase"},
                                      "202": {"description": "Submitted to the delivery worker"},
                                      "409": {"description": "REQUOTE_REQUIRED with details.reason and details.quote (ModelQuote), or IDEMPOTENCY_CONFLICT"}}),
            "/runs/{run_id}/live/inventory/quote": live_post("Compare hold and resale using only BUYER free IC",
                "InventoryRequest", {"200": {"description": "Read-only inventory plans", **content("InventoryQuote")}}),
            "/runs/{run_id}/live/inventory/confirm": live_post("Confirm one LIMIT FOK sale without inference",
                "InventoryConfirmation", {
                    "200": {"description": "Original sale receipt", **content("InventoryReceipt")},
                    "403": {"description": "Buyer or quote owner mismatch, or confirmation missing"},
                    "409": {"description": "REQUOTE_REQUIRED with details.quote or IDEMPOTENCY_CONFLICT"},
                    "422": {"description": "Invalid input or order rejected"}}),
            "/runs/{run_id}/live/actions": live_post("Local market-demo operator-only trading step", "MarketAction",
                {"200": {"description": "Trading decisions with balances and order IDs"}}),
            "/runs/{run_id}/live/calls": {"post": {"summary": "Confirm one real delivery with Idempotency-Key", "responses": {"202": {"description": "Submitted"}, "200": {"description": "Existing task or blocked purchase"}}}},
            "/runs/{run_id}/live/calls/{task_id}": {"get": {"summary": "Private answer and settlement", "responses": {"200": {"description": "Delivery"}}}},
            "/runs/{run_id}/live/calls/{task_id}/reconcile": {"post": {"summary": "Operator reconciliation of verified IC", "responses": {"200": {"description": "Resolved"}}}},
            "/runs/{run_id}/orders": {
                "get": {"summary": "Query authorized orders", "responses": {"200": {"description": "Orders"}}},
                "post": {"summary": "Place LIMIT or protected MARKET order", "responses": {"201": {"description": "Order applied"}}},
            },
            "/runs/{run_id}/orders/{order_id}": {"get": {"summary": "Order details, fills & ledger entries", "responses": {"200": {"description": "Order detail"}}}},
            "/runs/{run_id}/orders/{order_id}/cancel": {"post": {"summary": "Cancel active order", "responses": {"200": {"description": "Cancelled"}}}},
            "/runs/{run_id}/orders/{order_id}/replace": {"post": {"summary": "Atomic cancel-and-replace order", "responses": {"200": {"description": "Replaced"}}}},
            "/runs/{run_id}/commands/{command_id}": {"get": {"summary": "Command & idempotency status", "responses": {"200": {"description": "Command record"}}}},
            "/runs/{run_id}/accounts/{account_id}/balances": {"get": {"summary": "Cash & IC bucket balances", "responses": {"200": {"description": "Balances"}}}},
            "/runs/{run_id}/accounts/{account_id}/ledger": {"get": {"summary": "Auditable double-entry journal postings", "responses": {"200": {"description": "Ledger"}}}},
            "/runs/{run_id}/tasks": {
                "get": {"summary": "List tasks", "responses": {"200": {"description": "Tasks"}}},
                "post": {"summary": "Submit parent task order", "responses": {"201": {"description": "Task created"}}},
            },
            "/runs/{run_id}/tasks/{task_id}": {"get": {"summary": "Task progress, budget, receipts", "responses": {"200": {"description": "Task detail"}}}},
            "/runs/{run_id}/tasks/{task_id}/cancel": {"post": {"summary": "Cancel and drain task", "responses": {"200": {"description": "Task draining/cancelled"}}}},
            "/runs/{run_id}/tasks/{task_id}/timeline": {"get": {"summary": "Full causal timeline: decisions -> child orders -> trades -> ledger -> reservations -> receipts", "responses": {"200": {"description": "Timeline"}}}},
            "/runs/{run_id}/strategies": {"get": {"summary": "List strategies & inventory metrics", "responses": {"200": {"description": "Strategies"}}}},
            "/runs/{run_id}/strategies/{strategy_id}/control": {"post": {"summary": "Enable/disable or tune strategy parameters", "responses": {"200": {"description": "Updated"}}}},
            "/runs/{run_id}/decisions": {"get": {"summary": "Audit log of strategy decisions & features", "responses": {"200": {"description": "Decisions"}}}},
            "/runs/{run_id}/metrics": {"get": {"summary": "Market, throughput, utilization & MM PnL metrics", "responses": {"200": {"description": "Metrics"}}}},
            "/runs/{run_id}/audit/check": {"get": {"summary": "Operator-only conservation invariants & state digest", "responses": {"200": {"description": "Audit check"}}}},
        },
        "components": {
            "schemas": {
                "QuoteRequest": {"type": "object", "properties": fields, "required": required,
                                 "additionalProperties": False},
                "QuoteConfirmation": {"type": "object", "properties": {**fields, **confirmation},
                                      "required": required + list(confirmation), "additionalProperties": False},
                "InventoryRequest": {"type": "object", "additionalProperties": False,
                                     "required": inventory_fields, "properties": inventory},
                "InventoryConfirmation": {"type": "object", "additionalProperties": False,
                                          "required": inventory_fields + list(sale), "properties": {**inventory, **sale}},
                "InventoryQuote": {"type": "object", "properties": {
                    "quote_id": string, "task_id": string, "instrument_id": string, "account_id": string,
                    "run_id": string, "asof_seq": integer, "expires_ms": integer, "required_ic": integer,
                    "recommended_lots": maybe_amount, "bid_depth_lots": integer, "explanation": string,
                    "break_even": {"type": ["object", "null"], "properties": {"numerator": integer, "denominator": integer}},
                    "flows": {"type": "object"}, "sell_block": {"type": ["string", "null"]},
                    "plans": {"type": "array", "items": {"type": "object", "properties": {
                        "sell_lots": integer, "proceeds_u": integer, "remaining_ic": integer,
                        "buy_lots": integer, "rebuy_u": maybe_amount, "reason": {"type": ["string", "null"]},
                        "score": maybe_amount, "expected_net_x10000": maybe_amount,
                        "vs_hold_x10000": {**maybe_amount, "description": "Plan minus hold, in 1/10000 virtual u"}}}}}},
                "InventoryReceipt": {"type": "object", "properties": {
                    "order_id": string, "order": {"type": "object"}, "decision": {"type": "object"},
                    "trades": {"type": "array", "items": {"type": "object"}}, "proceeds_u": integer,
                    "remaining_ic": integer, "cash_free_u": integer, "net_u": integer}},
                "MarketAction": {"type": "object", "required": ["action", "instrument_id"],
                                 "additionalProperties": False, "properties": {
                                     "instrument_id": string, "action": {"enum": ["RELEASE", "SWEEP", "REQUOTE", "INVENTORY_BID"]}}},
                "ModelQuote": {"type": "object", "properties": {
                    "quote_id": string, "run_id": string, "account_id": string, "meter": string,
                    "quoted_ms": integer, "expires_ms": integer, "asof_seq": integer, "explanation": string,
                    "recommended_id": {"type": ["string", "null"]}, "max_cost_u": maybe_amount,
                    "difference_u": {**maybe_amount, "description": "Runner-up spend minus recommended spend"},
                    "candidates": {"type": "array", "items": {"type": "object", "properties": {
                        "model": string, "instrument_id": string, "reason": {"type": ["string", "null"]},
                        "required_ic": integer, "free_ic": integer, "missing_ic": integer,
                        "estimated_cost_u": maybe_amount, "premium_u": integer, "score_u": maybe_amount,
                        "difference_u": integer, "buy_lots": integer, "executable_lots": integer,
                        "average_ticks": {"type": ["object", "null"], "properties": {"sum_ticks": integer, "lots": integer}},
                        "worst_ticks": maybe_amount, "orders": {"type": "array", "items": {"type": "object",
                            "properties": {"price_ticks": integer, "qty_lots": integer, "instrument_id": string}}}}}}}},
                "PlaceOrderRequest": {
                    "type": "object",
                    "required": ["client_order_id", "instrument_id", "side", "type", "tif", "price_ticks", "qty_lots"],
                    "additionalProperties": False,
                    "properties": {
                        "client_order_id": {"type": "string"},
                        "instrument_id": {"type": "string"},
                        "side": {"type": "string", "enum": ["BUY", "SELL"]},
                        "type": {"type": "string", "enum": ["LIMIT", "MARKET"]},
                        "tif": {"type": "string", "enum": ["GTC", "IOC", "FOK", "BATCH"]},
                        "post_only": {"type": "boolean", "default": False},
                        "price_ticks": {"type": "integer", "minimum": 1},
                        "qty_lots": {"type": "integer", "minimum": 1},
                    },
                },
                "CreateTaskRequest": {
                    "type": "object",
                    "required": ["client_task_id", "kind", "workload_id", "target_count", "budget_u", "deadline_ms"],
                    "additionalProperties": False,
                    "properties": {
                        "client_task_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["CODE_EVAL", "DOC", "BATCH"]},
                        "workload_id": {"type": "string"},
                        "target_count": {"type": "integer", "minimum": 1, "maximum": 10000},
                        "budget_u": {"type": "integer", "minimum": 1},
                        "deadline_ms": {"type": "integer", "minimum": 1},
                        "allowed_instruments": {"type": "array", "items": {"type": "string"}},
                        "allowed_external_models": {"type": "array", "items": {"type": "string"}},
                        "quality_min_bps": {"type": "integer", "minimum": 0, "maximum": 10000},
                        "allow_external": {"type": "boolean"},
                        "allow_switch": {"type": "boolean"},
                        "max_parallel": {"type": "integer", "minimum": 1},
                        "policy": {"type": "string", "enum": ["DEADLINE", "TWAP", "OPPORTUNISTIC", "QUALITY_AWARE", "VWAP"]},
                        "max_child_lots": {"type": "integer", "minimum": 1},
                        "slippage_bps": {"type": "integer", "minimum": 0},
                        "max_price_ticks": {"type": ["integer", "null"], "minimum": 1},
                        "auto_sell_surplus": {"type": "boolean"},
                    },
                },
                "ErrorResponse": {
                    "type": "object",
                    "required": ["command_id", "code", "retryable", "message", "details", "last_seq"],
                    "properties": {
                        "command_id": {"type": ["string", "null"]},
                        "code": {"type": "string"},
                        "retryable": {"type": "boolean"},
                        "message": {"type": "string"},
                        "details": {"type": "object"},
                        "last_seq": {"type": "integer"},
                    },
                },
            }
        },
    }
