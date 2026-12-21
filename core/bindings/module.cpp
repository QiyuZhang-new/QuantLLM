#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <limits>
#include <string>
#include <vector>

#include "tokenx/engine.hpp"

namespace {

using namespace tokenx;

bool get_str(PyObject* dict, const char* key, std::string& out, bool required = true,
             const std::string& def = "") {
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) {
        if (required) {
            PyErr_Format(PyExc_ValueError, "Missing required string field: %s", key);
            return false;
        }
        out = def;
        return true;
    }
    if (!PyUnicode_Check(val)) {
        PyErr_Format(PyExc_TypeError, "Field '%s' must be str", key);
        return false;
    }
    Py_ssize_t len = 0;
    const char* s = PyUnicode_AsUTF8AndSize(val, &len);
    if (!s) return false;
    out.assign(s, static_cast<std::size_t>(len));
    return true;
}

bool get_opt_str(PyObject* dict, const char* key, std::optional<std::string>& out) {
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) {
        out = std::nullopt;
        return true;
    }
    if (!PyUnicode_Check(val)) {
        PyErr_Format(PyExc_TypeError, "Field '%s' must be str or None", key);
        return false;
    }
    Py_ssize_t len = 0;
    const char* s = PyUnicode_AsUTF8AndSize(val, &len);
    if (!s) return false;
    out = std::string(s, static_cast<std::size_t>(len));
    return true;
}

bool get_int(PyObject* dict, const char* key, std::int64_t& out, bool required = true,
             std::int64_t def = 0, bool* overflowed = nullptr) {
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) {
        if (required) {
            PyErr_Format(PyExc_ValueError, "Missing required int field: %s", key);
            return false;
        }
        out = def;
        return true;
    }
    if (PyBool_Check(val) || !PyLong_Check(val)) {
        PyErr_Format(PyExc_TypeError, "Field '%s' must be int", key);
        return false;
    }
    int ov = 0;
    long long v = PyLong_AsLongLongAndOverflow(val, &ov);
    if (ov != 0 || PyErr_Occurred() || v > MAX_SAFE_INT || v < -MAX_SAFE_INT) {
        PyErr_Clear();
        if (overflowed) *overflowed = true;
        out = 0;
        return true;
    }
    out = static_cast<std::int64_t>(v);
    return true;
}

bool get_opt_int(PyObject* dict, const char* key, std::optional<std::int64_t>& out,
                 bool* overflowed = nullptr) {
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) {
        out = std::nullopt;
        return true;
    }
    std::int64_t tmp = 0;
    if (!get_int(dict, key, tmp, true, 0, overflowed)) return false;
    out = tmp;
    return true;
}

bool get_bool(PyObject* dict, const char* key, bool& out, bool def = false) {
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) {
        out = def;
        return true;
    }
    if (!PyBool_Check(val)) {
        PyErr_Format(PyExc_TypeError, "Field '%s' must be bool", key);
        return false;
    }
    out = (val == Py_True);
    return true;
}

bool get_str_list(PyObject* dict, const char* key, std::vector<std::string>& out) {
    out.clear();
    PyObject* val = PyDict_GetItemString(dict, key);
    if (!val || val == Py_None) return true;
    if (!PyList_Check(val) && !PyTuple_Check(val)) {
        PyErr_Format(PyExc_TypeError, "Field '%s' must be list of str", key);
        return false;
    }
    PyObject* seq = PySequence_Fast(val, "expected sequence");
    if (!seq) return false;
    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(seq, i);
        if (!PyUnicode_Check(item)) {
            Py_DECREF(seq);
            PyErr_Format(PyExc_TypeError, "List '%s' must contain str", key);
            return false;
        }
        Py_ssize_t len = 0;
        const char* s = PyUnicode_AsUTF8AndSize(item, &len);
        out.emplace_back(s, static_cast<std::size_t>(len));
    }
    Py_DECREF(seq);
    return true;
}

bool parse_place_order(PyObject* p, PlaceOrderCmd& cmd, bool& overflowed) {
    std::string side_s, type_s, tif_s;
    if (!get_str(p, "account_id", cmd.account_id)) return false;
    if (!get_str(p, "client_order_id", cmd.client_order_id)) return false;
    if (!get_str(p, "instrument_id", cmd.instrument_id)) return false;
    if (!get_str(p, "side", side_s)) return false;
    if (!get_str(p, "type", type_s, false, "LIMIT")) return false;
    if (!get_str(p, "tif", tif_s, false, "GTC")) return false;
    if (!get_bool(p, "post_only", cmd.post_only, false)) return false;
    if (!get_int(p, "price_ticks", cmd.price_ticks, false, 0, &overflowed)) return false;
    if (!get_int(p, "qty_lots", cmd.qty_lots, false, 0, &overflowed)) return false;
    if (!get_opt_str(p, "task_id", cmd.task_id)) return false;
    if (!get_opt_str(p, "decision_id", cmd.decision_id)) return false;
    if (!get_opt_int(p, "plan_version", cmd.plan_version, &overflowed)) return false;

    auto sd = parse_side(side_s);
    auto ot = parse_order_type(type_s);
    auto tf = parse_tif(tif_s);
    if (!sd) { PyErr_SetString(PyExc_ValueError, "Invalid side"); return false; }
    if (!ot) { PyErr_SetString(PyExc_ValueError, "Invalid order type"); return false; }
    if (!tf) { PyErr_SetString(PyExc_ValueError, "Invalid tif"); return false; }
    cmd.side = *sd;
    cmd.type = *ot;
    cmd.tif = *tf;
    return true;
}

bool parse_envelope(PyObject* dict, CommandEnvelope& env, bool& overflowed) {
    if (!PyDict_Check(dict)) {
        PyErr_SetString(PyExc_TypeError, "Command envelope must be a dict");
        return false;
    }
    if (!get_int(dict, "cmd_seq", env.cmd_seq, true, 0, &overflowed)) return false;
    if (!get_int(dict, "ts_ms", env.ts_ms, true, 0, &overflowed)) return false;
    if (!get_str(dict, "run_id", env.run_id, false, "")) return false;
    if (!get_str(dict, "command_id", env.command_id, false, "")) return false;
    if (!get_str(dict, "actor_id", env.actor_id, false, "system")) return false;
    if (!get_str(dict, "actor_role", env.actor_role, false, "internal")) return false;

    std::string kind;
    if (!get_str(dict, "kind", kind)) return false;
    PyObject* p = PyDict_GetItemString(dict, "payload");
    if (!p || !PyDict_Check(p)) {
        PyErr_SetString(PyExc_ValueError, "Command payload must be a dict");
        return false;
    }

    if (kind == "InitRun") {
        InitRunCmd cmd;
        std::string mm_s;
        if (!get_str(p, "market_mode", mm_s, false, "HYBRID")) return false;
        auto mm = parse_market_mode(mm_s);
        if (!mm) { PyErr_SetString(PyExc_ValueError, "Invalid market_mode"); return false; }
        cmd.market_mode = *mm;
        if (!get_int(p, "lot_ic", cmd.lot_ic, false, 1000, &overflowed)) return false;
        if (!get_int(p, "tick_size_u", cmd.tick_size_u, false, 100, &overflowed)) return false;
        if (!get_int(p, "fee_bps", cmd.fee_bps, false, 0, &overflowed)) return false;
        PyObject* rsk = PyDict_GetItemString(p, "risk");
        if (rsk && PyDict_Check(rsk)) {
            if (!get_int(rsk, "max_qty_lots", cmd.risk.max_qty_lots, false, 100, &overflowed)) return false;
            if (!get_int(rsk, "max_open_orders_per_account", cmd.risk.max_open_orders_per_account, false, 64, &overflowed)) return false;
            if (!get_int(rsk, "max_price_ticks", cmd.risk.max_price_ticks, false, 100000, &overflowed)) return false;
            if (!get_int(rsk, "max_pending_commands", cmd.risk.max_pending_commands, false, 8192, &overflowed)) return false;
            if (!get_int(rsk, "max_commands_per_second", cmd.risk.max_commands_per_second, false, 50, &overflowed)) return false;
            if (!get_int(rsk, "max_reservations_per_account", cmd.risk.max_reservations_per_account, false, 16, &overflowed)) return false;
        }
        PyObject* insts = PyDict_GetItemString(p, "instruments");
        if (!insts || !PyList_Check(insts)) {
            PyErr_SetString(PyExc_ValueError, "InitRun requires instruments list");
            return false;
        }
        Py_ssize_t n = PyList_Size(insts);
        for (Py_ssize_t i = 0; i < n; ++i) {
            PyObject* it = PyList_GetItem(insts, i);
            if (!PyDict_Check(it)) { PyErr_SetString(PyExc_TypeError, "Instrument must be dict"); return false; }
            InstrumentDef d;
            if (!get_str(it, "id", d.id)) return false;
            if (!get_str(it, "model", d.model, false, "fast-v1")) return false;
            if (!get_str(it, "meter_version", d.meter_version, false, "meter-v1")) return false;
            if (!get_str(it, "service_tier", d.service_tier, false, "STANDARD")) return false;
            if (!get_int(it, "start_ms", d.start_ms, false, 0, &overflowed)) return false;
            if (!get_int(it, "expiry_ms", d.expiry_ms, false, 0, &overflowed)) return false;
            if (!get_int(it, "lot_ic", d.lot_ic, false, cmd.lot_ic, &overflowed)) return false;
            if (!get_int(it, "tick_size_u", d.tick_size_u, false, cmd.tick_size_u, &overflowed)) return false;
            if (!get_int(it, "ref_ticks", d.ref_ticks, false, 100, &overflowed)) return false;
            if (!get_int(it, "quality_code_bps", d.quality_code_bps, false, 8000, &overflowed)) return false;
            cmd.instruments.push_back(std::move(d));
        }
        env.payload = std::move(cmd);
    } else if (kind == "IssueQuota") {
        IssueQuotaCmd cmd;
        if (!get_str(p, "account_id", cmd.account_id)) return false;
        if (!get_str(p, "role", cmd.role, false, "trader")) return false;
        if (!get_int(p, "cash_u", cmd.cash_u, false, 0, &overflowed)) return false;
        if (!get_str(p, "instrument_id", cmd.instrument_id, false, "")) return false;
        if (!get_int(p, "qty_ic", cmd.qty_ic, false, 0, &overflowed)) return false;
        if (!get_int(p, "subscription_cost_u", cmd.subscription_cost_u, false, 0, &overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "SetAccountStatus") {
        SetAccountStatusCmd cmd;
        if (!get_str(p, "account_id", cmd.account_id)) return false;
        if (!get_bool(p, "active", cmd.active, true)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "OpenAuction") {
        OpenAuctionCmd cmd;
        if (!get_str(p, "instrument_id", cmd.instrument_id)) return false;
        if (!get_str(p, "auction_id", cmd.auction_id, false, "")) return false;
        if (!get_opt_int(p, "anchor_override_ticks", cmd.anchor_override_ticks, &overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ClearAuction") {
        ClearAuctionCmd cmd;
        std::string np_s;
        if (!get_str(p, "instrument_id", cmd.instrument_id)) return false;
        if (!get_str(p, "auction_id", cmd.auction_id, false, "")) return false;
        if (!get_str(p, "next_phase", np_s, false, "CLOB")) return false;
        auto np = parse_market_phase(np_s);
        if (!np) { PyErr_SetString(PyExc_ValueError, "Invalid next_phase"); return false; }
        cmd.next_phase = *np;
        env.payload = std::move(cmd);
    } else if (kind == "ExpireInstrument") {
        ExpireInstrumentCmd cmd;
        if (!get_str(p, "instrument_id", cmd.instrument_id)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "PlaceOrder") {
        PlaceOrderCmd cmd;
        if (!parse_place_order(p, cmd, overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "CancelOrder") {
        CancelOrderCmd cmd;
        if (!get_str(p, "account_id", cmd.account_id, false, "")) return false;
        if (!get_str(p, "order_id", cmd.order_id)) return false;
        if (!get_str(p, "reason", cmd.reason, false, "USER_CANCEL")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ReplaceOrder") {
        ReplaceOrderCmd cmd;
        if (!get_str(p, "account_id", cmd.account_id)) return false;
        if (!get_str(p, "old_order_id", cmd.old_order_id)) return false;
        PyObject* np = PyDict_GetItemString(p, "new_order");
        if (!np || !PyDict_Check(np)) { PyErr_SetString(PyExc_ValueError, "ReplaceOrder requires new_order dict"); return false; }
        if (!parse_place_order(np, cmd.new_order, overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "CreateTask") {
        CreateTaskCmd cmd;
        if (!get_str(p, "task_id", cmd.task_id)) return false;
        if (!get_str(p, "client_task_id", cmd.client_task_id, false, "")) return false;
        if (!get_str(p, "account_id", cmd.account_id)) return false;
        if (!get_str(p, "kind", cmd.kind, false, "CODE_EVAL")) return false;
        if (!get_str(p, "workload_id", cmd.workload_id, false, "")) return false;
        if (!get_int(p, "target_count", cmd.target_count, false, 1, &overflowed)) return false;
        if (!get_int(p, "budget_u", cmd.budget_u, true, 0, &overflowed)) return false;
        if (!get_int(p, "deadline_ms", cmd.deadline_ms, true, 0, &overflowed)) return false;
        if (!get_str(p, "policy", cmd.policy, false, "DEADLINE")) return false;
        if (!get_int(p, "quality_min_bps", cmd.quality_min_bps, false, 7800, &overflowed)) return false;
        if (!get_bool(p, "allow_external", cmd.allow_external, false)) return false;
        if (!get_bool(p, "allow_switch", cmd.allow_switch, false)) return false;
        if (!get_int(p, "max_parallel", cmd.max_parallel, false, 2, &overflowed)) return false;
        if (!get_int(p, "max_child_lots", cmd.max_child_lots, false, 5, &overflowed)) return false;
        if (!get_int(p, "slippage_bps", cmd.slippage_bps, false, 200, &overflowed)) return false;
        if (!get_opt_int(p, "max_price_ticks", cmd.max_price_ticks, &overflowed)) return false;
        if (!get_bool(p, "auto_sell_surplus", cmd.auto_sell_surplus, false)) return false;
        if (!get_str_list(p, "allowed_instruments", cmd.allowed_instruments)) return false;
        if (!get_str_list(p, "allowed_external_models", cmd.allowed_external_models)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "StopTask") {
        StopTaskCmd cmd;
        std::string st_s;
        if (!get_str(p, "account_id", cmd.account_id, false, "")) return false;
        if (!get_str(p, "task_id", cmd.task_id)) return false;
        if (!get_str(p, "reason", cmd.reason, false, "USER_STOP")) return false;
        if (!get_str(p, "target_state", st_s, false, "DRAINING")) return false;
        auto st = parse_task_state(st_s);
        if (!st) { PyErr_SetString(PyExc_ValueError, "Invalid target_state"); return false; }
        cmd.target_state = *st;
        if (!get_opt_int(p, "completed_count", cmd.completed_count, &overflowed)) return false;
        if (!get_opt_int(p, "late_count", cmd.late_count, &overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "SetPlan") {
        SetPlanCmd cmd;
        std::string st_s;
        if (!get_str(p, "account_id", cmd.account_id, false, "")) return false;
        if (!get_str(p, "task_id", cmd.task_id)) return false;
        if (!get_int(p, "plan_version", cmd.plan_version, false, 1, &overflowed)) return false;
        if (!get_str(p, "state", st_s, false, "PLANNING")) return false;
        auto st = parse_task_state(st_s);
        if (!st) { PyErr_SetString(PyExc_ValueError, "Invalid state"); return false; }
        cmd.state = *st;
        if (!get_str(p, "reason_code", cmd.reason_code, false, "PLAN_UPDATED")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ReserveCall") {
        ReserveCallCmd cmd;
        std::string src_s;
        if (!get_str(p, "reservation_id", cmd.reservation_id)) return false;
        if (!get_str(p, "account_id", cmd.account_id)) return false;
        if (!get_str(p, "task_id", cmd.task_id, false, "")) return false;
        if (!get_str(p, "item_id", cmd.item_id, false, "")) return false;
        if (!get_int(p, "attempt", cmd.attempt, false, 1, &overflowed)) return false;
        if (!get_str(p, "source", src_s, false, "INTERNAL")) return false;
        auto src = parse_reservation_source(src_s);
        if (!src) { PyErr_SetString(PyExc_ValueError, "Invalid reservation source"); return false; }
        cmd.source = *src;
        if (!get_opt_str(p, "instrument_id", cmd.instrument_id)) return false;
        if (!get_str(p, "endpoint_id", cmd.endpoint_id, false, "")) return false;
        if (!get_str(p, "quote_id", cmd.quote_id, false, "")) return false;
        if (!get_int(p, "reserved_ic", cmd.reserved_ic, false, 0, &overflowed)) return false;
        if (!get_int(p, "reserved_u", cmd.reserved_u, false, 0, &overflowed)) return false;
        if (!get_int(p, "input_upper", cmd.input_upper, false, 0, &overflowed)) return false;
        if (!get_int(p, "output_cap", cmd.output_cap, false, 0, &overflowed)) return false;
        if (!get_int(p, "expires_at_ms", cmd.expires_at_ms, false, 0, &overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "MarkDispatched") {
        MarkDispatchedCmd cmd;
        if (!get_str(p, "reservation_id", cmd.reservation_id)) return false;
        if (!get_str(p, "endpoint_id", cmd.endpoint_id, false, "")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "SettleCall") {
        SettleCallCmd cmd;
        if (!get_str(p, "reservation_id", cmd.reservation_id)) return false;
        if (!get_str(p, "receipt_id", cmd.receipt_id)) return false;
        if (!get_str(p, "endpoint_id", cmd.endpoint_id, false, "")) return false;
        if (!get_int(p, "attempt", cmd.attempt, false, 1, &overflowed)) return false;
        if (!get_int(p, "total_input", cmd.total_input, false, 0, &overflowed)) return false;
        if (!get_int(p, "cached_input", cmd.cached_input, false, 0, &overflowed)) return false;
        if (!get_int(p, "output_tokens", cmd.output_tokens, false, 0, &overflowed)) return false;
        if (!get_int(p, "actual_u", cmd.actual_u, false, 0, &overflowed)) return false;
        if (!get_bool(p, "is_late", cmd.is_late, false)) return false;
        if (!get_bool(p, "passed", cmd.passed, true)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "FailCall") {
        FailCallCmd cmd;
        if (!get_str(p, "reservation_id", cmd.reservation_id)) return false;
        if (!get_str(p, "receipt_id", cmd.receipt_id, false, "")) return false;
        if (!get_bool(p, "not_executed", cmd.not_executed, true)) return false;
        if (!get_bool(p, "unknown_outcome", cmd.unknown_outcome, false)) return false;
        if (!get_str(p, "reason", cmd.reason, false, "PROVIDER_ERROR")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ReconcileCall") {
        ReconcileCallCmd cmd;
        if (!get_str(p, "reservation_id", cmd.reservation_id)) return false;
        if (!get_str(p, "operator_id", cmd.operator_id, false, "operator")) return false;
        if (!get_int(p, "used_ic", cmd.used_ic, false, 0, &overflowed)) return false;
        if (!get_int(p, "actual_u", cmd.actual_u, false, 0, &overflowed)) return false;
        if (!get_str(p, "reason", cmd.reason, false, "OPERATOR_RECONCILE")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ApplyQuote") {
        ApplyQuoteCmd cmd;
        if (!get_str(p, "source", cmd.source, false, "fixture")) return false;
        if (!get_str(p, "instrument_id", cmd.instrument_id, false, "")) return false;
        if (!get_opt_int(p, "ref_ticks", cmd.ref_ticks, &overflowed)) return false;
        if (!get_str(p, "quote_id", cmd.quote_id, false, "")) return false;
        if (!get_int(p, "effective_ms", cmd.effective_ms, false, 0, &overflowed)) return false;
        if (!get_str(p, "payload_json", cmd.payload_json, false, "{}")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "ApplyShock") {
        ApplyShockCmd cmd;
        if (!get_str(p, "shock_id", cmd.shock_id)) return false;
        if (!get_str(p, "kind", cmd.kind)) return false;
        if (!get_str(p, "target_id", cmd.target_id, false, "")) return false;
        if (!get_int(p, "effective_ms", cmd.effective_ms, false, 0, &overflowed)) return false;
        if (!get_opt_int(p, "duration_ms", cmd.duration_ms, &overflowed)) return false;
        if (!get_str(p, "params_json", cmd.params_json, false, "{}")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "EndShock") {
        EndShockCmd cmd;
        if (!get_str(p, "shock_id", cmd.shock_id)) return false;
        if (!get_int(p, "effective_ms", cmd.effective_ms, false, 0, &overflowed)) return false;
        env.payload = std::move(cmd);
    } else if (kind == "RecordDecision") {
        RecordDecisionCmd cmd;
        if (!get_str(p, "decision_id", cmd.decision_id)) return false;
        if (!get_str(p, "strategy_id", cmd.strategy_id)) return false;
        if (!get_str(p, "account_id", cmd.account_id, false, "")) return false;
        if (!get_int(p, "observed_seq", cmd.observed_seq, false, 0, &overflowed)) return false;
        if (!get_str(p, "reason_code", cmd.reason_code, false, "")) return false;
        if (!get_str(p, "features_json", cmd.features_json, false, "{}")) return false;
        if (!get_str(p, "intent_ids_json", cmd.intent_ids_json, false, "[]")) return false;
        env.payload = std::move(cmd);
    } else if (kind == "SetStrategy") {
        SetStrategyCmd cmd;
        if (!get_str(p, "strategy_id", cmd.strategy_id)) return false;
        if (!get_str(p, "account_id", cmd.account_id, false, "")) return false;
        if (!get_bool(p, "enabled", cmd.enabled, true)) return false;
        if (!get_str(p, "params_json", cmd.params_json, false, "{}")) return false;
        if (!get_bool(p, "cancel_open_orders", cmd.cancel_open_orders, true)) return false;
        env.payload = std::move(cmd);
    } else {
        PyErr_Format(PyExc_ValueError, "Unknown command kind: %s", kind.c_str());
        return false;
    }
    return true;
}

typedef struct {
    PyObject_HEAD
    Engine* eng;
} PyEngineObject;

static void PyEngine_dealloc(PyEngineObject* self) {
    delete self->eng;
    self->eng = nullptr;
    Py_TYPE(self)->tp_free((PyObject*)self);
}

static PyObject* PyEngine_new(PyTypeObject* type, PyObject* args, PyObject* kwds) {
    (void)args;
    (void)kwds;
    PyEngineObject* self = (PyEngineObject*)type->tp_alloc(type, 0);
    if (self) {
        self->eng = new Engine();
    }
    return (PyObject*)self;
}

static PyObject* PyEngine_apply(PyEngineObject* self, PyObject* args) {
    PyObject* env_dict = nullptr;
    if (!PyArg_ParseTuple(args, "O", &env_dict)) return nullptr;

    CommandEnvelope env;
    bool overflowed = false;
    if (!parse_envelope(env_dict, env, overflowed)) return nullptr;

    ApplyResult res;
    if (overflowed) {
        res.accepted = false;
        res.code = "NUMERIC_OVERFLOW";
        res.message = "Integer parameter exceeds MAX_SAFE_INT (9007199254740991).";
    } else {
        Py_BEGIN_ALLOW_THREADS
        res = self->eng->apply(env);
        Py_END_ALLOW_THREADS
    }

    PyObject* out = PyDict_New();
    if (!out) return nullptr;
    PyDict_SetItemString(out, "accepted", res.accepted ? Py_True : Py_False);
    PyDict_SetItemString(out, "fatal_invariant_failure", res.fatal_invariant_failure ? Py_True : Py_False);

    PyObject* code_o = PyUnicode_FromString(res.code.c_str());
    PyObject* msg_o = PyUnicode_FromString(res.message.c_str());
    PyObject* det_o = PyUnicode_FromString(res.details_json.c_str());
    PyObject* res_o = PyUnicode_FromString(res.result_json.c_str());
    PyDict_SetItemString(out, "code", code_o);
    PyDict_SetItemString(out, "message", msg_o);
    PyDict_SetItemString(out, "details_json", det_o);
    PyDict_SetItemString(out, "result_json", res_o);
    Py_DECREF(code_o); Py_DECREF(msg_o); Py_DECREF(det_o); Py_DECREF(res_o);

    PyObject* evs = PyList_New(static_cast<Py_ssize_t>(res.events.size()));
    for (std::size_t i = 0; i < res.events.size(); ++i) {
        const auto& e = res.events[i];
        PyObject* ed = PyDict_New();
        PyObject* v_o = PyLong_FromLong(e.v);
        PyObject* seq_o = PyLong_FromLongLong(e.seq);
        PyObject* cseq_o = PyLong_FromLongLong(e.cmd_seq);
        PyObject* ts_o = PyLong_FromLongLong(e.ts_ms);
        PyObject* k_o = PyUnicode_FromString(e.kind.c_str());
        PyObject* p_o = PyUnicode_FromString(e.payload_json.c_str());
        PyDict_SetItemString(ed, "v", v_o);
        PyDict_SetItemString(ed, "seq", seq_o);
        PyDict_SetItemString(ed, "cmd_seq", cseq_o);
        PyDict_SetItemString(ed, "ts_ms", ts_o);
        PyDict_SetItemString(ed, "kind", k_o);
        PyDict_SetItemString(ed, "payload_json", p_o);
        Py_DECREF(v_o); Py_DECREF(seq_o); Py_DECREF(cseq_o); Py_DECREF(ts_o); Py_DECREF(k_o); Py_DECREF(p_o);
        PyList_SET_ITEM(evs, static_cast<Py_ssize_t>(i), ed);
    }
    PyDict_SetItemString(out, "events", evs);
    Py_DECREF(evs);
    return out;
}

static PyObject* PyEngine_snapshot_json(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    std::string s;
    Py_BEGIN_ALLOW_THREADS
    s = self->eng->snapshot_json();
    Py_END_ALLOW_THREADS
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_restore_json(PyEngineObject* self, PyObject* args) {
    const char* data = nullptr;
    Py_ssize_t len = 0;
    if (!PyArg_ParseTuple(args, "s#", &data, &len)) return nullptr;
    std::string input(data, static_cast<std::size_t>(len));
    std::string err;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = self->eng->restore_json(input, err);
    Py_END_ALLOW_THREADS
    if (!ok) {
        PyErr_SetString(PyExc_ValueError, err.c_str());
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyObject* PyEngine_state_digest(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    std::string d;
    Py_BEGIN_ALLOW_THREADS
    d = self->eng->state_digest();
    Py_END_ALLOW_THREADS
    return PyUnicode_FromStringAndSize(d.data(), static_cast<Py_ssize_t>(d.size()));
}

static PyObject* PyEngine_check_invariants(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    auto err = self->eng->check_all_invariants();
    if (!err.has_value()) Py_RETURN_NONE;
    return PyUnicode_FromString(err->c_str());
}

static PyObject* PyEngine_book_snapshot_json(PyEngineObject* self, PyObject* args) {
    const char* inst = nullptr;
    Py_ssize_t depth = 10;
    if (!PyArg_ParseTuple(args, "s|n", &inst, &depth)) return nullptr;
    std::string s = self->eng->book_snapshot_json(inst, static_cast<std::size_t>(depth > 0 ? depth : 10));
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_account_balances_json(PyEngineObject* self, PyObject* args) {
    const char* acct = nullptr;
    if (!PyArg_ParseTuple(args, "s", &acct)) return nullptr;
    std::string s = self->eng->account_balances_json(acct);
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_all_accounts_json(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    std::string s = self->eng->all_accounts_json();
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_instruments_json(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    std::string s = self->eng->instruments_json();
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_order_json(PyEngineObject* self, PyObject* args) {
    const char* oid = nullptr;
    if (!PyArg_ParseTuple(args, "s", &oid)) return nullptr;
    std::string s = self->eng->order_json(oid);
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_task_json(PyEngineObject* self, PyObject* args) {
    const char* tid = nullptr;
    if (!PyArg_ParseTuple(args, "s", &tid)) return nullptr;
    std::string s = self->eng->task_json(tid);
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_reservation_json(PyEngineObject* self, PyObject* args) {
    const char* rid = nullptr;
    if (!PyArg_ParseTuple(args, "s", &rid)) return nullptr;
    std::string s = self->eng->reservation_json(rid);
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_audit_summary_json(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    std::string s = self->eng->audit_summary_json();
    return PyUnicode_FromStringAndSize(s.data(), static_cast<Py_ssize_t>(s.size()));
}

static PyObject* PyEngine_last_seq(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    return PyLong_FromLongLong(self->eng->last_seq());
}

static PyObject* PyEngine_last_cmd_seq(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    return PyLong_FromLongLong(self->eng->last_cmd_seq());
}

static PyObject* PyEngine_run_id(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    return PyUnicode_FromString(self->eng->run_id().c_str());
}

static PyObject* PyEngine_is_halted_fatal(PyEngineObject* self, PyObject* Py_UNUSED(ignored)) {
    return PyBool_FromLong(self->eng->is_halted_fatal() ? 1 : 0);
}

static PyMethodDef PyEngine_methods[] = {
    {"apply", (PyCFunction)PyEngine_apply, METH_VARARGS, "Apply a command envelope to the deterministic C++20 engine."},
    {"snapshot_json", (PyCFunction)PyEngine_snapshot_json, METH_NOARGS, "Return canonical JSON snapshot."},
    {"restore_json", (PyCFunction)PyEngine_restore_json, METH_VARARGS, "Restore engine state from snapshot JSON."},
    {"state_digest", (PyCFunction)PyEngine_state_digest, METH_NOARGS, "Return canonical SHA-256 state digest."},
    {"check_invariants", (PyCFunction)PyEngine_check_invariants, METH_NOARGS, "Verify all conservation & book invariants."},
    {"book_snapshot_json", (PyCFunction)PyEngine_book_snapshot_json, METH_VARARGS, "Return L-depth book snapshot JSON."},
    {"account_balances_json", (PyCFunction)PyEngine_account_balances_json, METH_VARARGS, "Return account balances JSON."},
    {"all_accounts_json", (PyCFunction)PyEngine_all_accounts_json, METH_NOARGS, "Return all account balances JSON."},
    {"instruments_json", (PyCFunction)PyEngine_instruments_json, METH_NOARGS, "Return instruments list JSON."},
    {"order_json", (PyCFunction)PyEngine_order_json, METH_VARARGS, "Return order JSON by order_id."},
    {"task_json", (PyCFunction)PyEngine_task_json, METH_VARARGS, "Return task JSON by task_id."},
    {"reservation_json", (PyCFunction)PyEngine_reservation_json, METH_VARARGS, "Return reservation JSON by reservation_id."},
    {"audit_summary_json", (PyCFunction)PyEngine_audit_summary_json, METH_NOARGS, "Return audit summary JSON."},
    {"last_seq", (PyCFunction)PyEngine_last_seq, METH_NOARGS, "Return last committed event seq."},
    {"last_cmd_seq", (PyCFunction)PyEngine_last_cmd_seq, METH_NOARGS, "Return last applied cmd_seq."},
    {"run_id", (PyCFunction)PyEngine_run_id, METH_NOARGS, "Return initialized run_id."},
    {"is_halted_fatal", (PyCFunction)PyEngine_is_halted_fatal, METH_NOARGS, "Return whether engine halted on invariant error."},
    {nullptr, nullptr, 0, nullptr}
};

static PyTypeObject PyEngineType = {
    PyVarObject_HEAD_INIT(nullptr, 0)
    "tokenx._core.Engine",
    sizeof(PyEngineObject),
    0,
    (destructor)PyEngine_dealloc,
    0, nullptr, nullptr, nullptr, nullptr,
    nullptr, nullptr, nullptr,
    nullptr, nullptr, nullptr, nullptr, nullptr,
    nullptr,
    Py_TPFLAGS_DEFAULT,
    "Deterministic C++20 single-writer exchange engine",
    nullptr, nullptr, nullptr, 0, nullptr, nullptr,
    PyEngine_methods,
    nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, 0,
    nullptr, nullptr, PyEngine_new,
    nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, nullptr, 0, nullptr, nullptr
};

static PyObject* mod_metered_ic(PyObject* Py_UNUSED(self), PyObject* args) {
    long long uncached = 0, cached = 0, output = 0;
    if (!PyArg_ParseTuple(args, "LLL", &uncached, &cached, &output)) return nullptr;
    Credits out = 0;
    if (!metered_ic(uncached, cached, output, out)) {
        PyErr_SetString(PyExc_OverflowError, "NUMERIC_OVERFLOW or negative token count");
        return nullptr;
    }
    return PyLong_FromLongLong(out);
}

static PyObject* mod_notional_u(PyObject* Py_UNUSED(self), PyObject* args) {
    long long px = 0, qty = 0, tick_size = 100;
    if (!PyArg_ParseTuple(args, "LL|L", &px, &qty, &tick_size)) return nullptr;
    Money out = 0;
    if (!notional_u(px, qty, tick_size, out)) {
        PyErr_SetString(PyExc_OverflowError, "NUMERIC_OVERFLOW or negative input");
        return nullptr;
    }
    return PyLong_FromLongLong(out);
}

static PyObject* mod_sha256_hex(PyObject* Py_UNUSED(self), PyObject* args) {
    const char* data = nullptr;
    Py_ssize_t len = 0;
    if (!PyArg_ParseTuple(args, "s#", &data, &len)) return nullptr;
    std::string h = sha256_hex(std::string_view(data, static_cast<std::size_t>(len)));
    return PyUnicode_FromStringAndSize(h.data(), static_cast<Py_ssize_t>(h.size()));
}

static PyMethodDef module_methods[] = {
    {"metered_ic", mod_metered_ic, METH_VARARGS, "Exact integer metered IC calculation."},
    {"notional_u", mod_notional_u, METH_VARARGS, "Exact integer notional_u calculation."},
    {"sha256_hex", mod_sha256_hex, METH_VARARGS, "Self-contained FIPS 180-4 SHA-256 hex digest."},
    {nullptr, nullptr, 0, nullptr}
};

static struct PyModuleDef core_module = {
    PyModuleDef_HEAD_INIT,
    "_core",
    "TokenX deterministic C++20 trading core",
    -1,
    module_methods,
    nullptr, nullptr, nullptr, nullptr
};

}  // namespace

PyMODINIT_FUNC PyInit__core(void) {
    if (PyType_Ready(&PyEngineType) < 0) return nullptr;
    PyObject* m = PyModule_Create(&core_module);
    if (!m) return nullptr;
    Py_INCREF(&PyEngineType);
    if (PyModule_AddObject(m, "Engine", (PyObject*)&PyEngineType) < 0) {
        Py_DECREF(&PyEngineType);
        Py_DECREF(m);
        return nullptr;
    }
    PyModule_AddIntConstant(m, "MAX_SAFE_INT", MAX_SAFE_INT);
    return m;
}
