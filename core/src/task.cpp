#include "tokenx/task.hpp"

// Task/Instrument/Reservation core structs are header-defined value types;
// this translation unit provides deterministic JSON serialization helpers
// used by Engine snapshots and read-only queries.

#include "tokenx/events.hpp"

namespace tokenx {

std::string serialize_instrument_json(const Instrument& inst) {
    JsonObj j;
    j.add_str("id", inst.id);
    j.add_str("model", inst.model);
    j.add_str("meter_version", inst.meter_version);
    j.add_str("service_tier", inst.service_tier);
    j.add_int("start_ms", inst.start_ms);
    j.add_int("expiry_ms", inst.expiry_ms);
    j.add_int("lot_ic", inst.lot_ic);
    j.add_int("tick_size_u", inst.tick_size_u);
    j.add_str("status", to_string(inst.status));
    j.add_str("phase", to_string(inst.phase));
    j.add_bool("halted", inst.halted);
    j.add_opt_int("ref_ticks", inst.ref_ticks);
    j.add_opt_int("last_trade_ticks", inst.last_trade_ticks);
    j.add_opt_str("active_auction_id", inst.active_auction_id);
    j.add_opt_int("auction_anchor_ticks", inst.auction_anchor_ticks);
    j.add_int("quality_code_bps", inst.quality_code_bps);
    return j.finish();
}

std::string serialize_task_json(const Task& t) {
    JsonObj j;
    j.add_str("task_id", t.task_id);
    j.add_str("client_task_id", t.client_task_id);
    j.add_str("account_id", t.account_id);
    j.add_str("kind", t.kind);
    j.add_str("workload_id", t.workload_id);
    j.add_int("target_count", t.target_count);
    j.add_int("completed_count", t.completed_count);
    j.add_int("late_count", t.late_count);
    j.add_int("budget_u", t.budget_u);
    j.add_int("spent_u", t.spent_u);
    j.add_int("committed_u", t.committed_u);
    j.add_int("deadline_ms", t.deadline_ms);
    j.add_int("plan_version", t.plan_version);
    j.add_str("state", to_string(t.state));
    j.add_str("policy", t.policy);
    j.add_int("quality_min_bps", t.quality_min_bps);
    j.add_bool("allow_external", t.allow_external);
    j.add_bool("allow_switch", t.allow_switch);
    j.add_int("max_parallel", t.max_parallel);
    j.add_int("max_child_lots", t.max_child_lots);
    j.add_int("slippage_bps", t.slippage_bps);
    j.add_opt_int("max_price_ticks", t.max_price_ticks);
    j.add_bool("auto_sell_surplus", t.auto_sell_surplus);
    std::string ai = "[";
    for (std::size_t i = 0; i < t.allowed_instruments.size(); ++i) {
        if (i) ai.push_back(',');
        ai.append(json_str(t.allowed_instruments[i]));
    }
    ai.push_back(']');
    j.add_raw("allowed_instruments", ai);
    std::string ae = "[";
    for (std::size_t i = 0; i < t.allowed_external_models.size(); ++i) {
        if (i) ae.push_back(',');
        ae.append(json_str(t.allowed_external_models[i]));
    }
    ae.push_back(']');
    j.add_raw("allowed_external_models", ae);
    j.add_str("last_reason", t.last_reason);
    return j.finish();
}

std::string serialize_reservation_json(const Reservation& r) {
    JsonObj j;
    j.add_str("reservation_id", r.reservation_id);
    j.add_str("account_id", r.account_id);
    j.add_str("task_id", r.task_id);
    j.add_str("item_id", r.item_id);
    j.add_int("attempt", r.attempt);
    j.add_str("source", to_string(r.source));
    j.add_opt_str("instrument_id", r.instrument_id);
    j.add_str("endpoint_id", r.endpoint_id);
    j.add_str("quote_id", r.quote_id);
    j.add_int("reserved_ic", r.reserved_ic);
    j.add_int("reserved_u", r.reserved_u);
    j.add_int("input_upper", r.input_upper);
    j.add_int("output_cap", r.output_cap);
    j.add_int("expires_at_ms", r.expires_at_ms);
    j.add_str("state", to_string(r.state));
    j.add_str("settled_receipt_id", r.settled_receipt_id);
    j.add_int("settled_total_input", r.settled_total_input);
    j.add_int("settled_cached_input", r.settled_cached_input);
    j.add_int("settled_output_tokens", r.settled_output_tokens);
    j.add_int("settled_used_ic", r.settled_used_ic);
    j.add_int("settled_released_ic", r.settled_released_ic);
    j.add_int("settled_expired_ic", r.settled_expired_ic);
    j.add_int("settled_charged_u", r.settled_charged_u);
    return j.finish();
}

}  // namespace tokenx
