#pragma once

#include <map>
#include <optional>
#include <string>
#include <vector>
#include "tokenx/types.hpp"

namespace tokenx {

struct Instrument {
    std::string id;
    std::string model;
    std::string meter_version = "meter-v1";
    std::string service_tier = "STANDARD";
    TsMs start_ms = 0;
    TsMs expiry_ms = 0;
    Credits lot_ic = 1000;
    Money tick_size_u = 100;
    InstrumentStatus status = InstrumentStatus::ACTIVE;
    MarketPhase phase = MarketPhase::CLOB;
    bool halted = false;
    std::optional<Tick> ref_ticks;
    std::optional<Tick> last_trade_ticks;
    std::optional<std::string> active_auction_id;
    std::optional<Tick> auction_anchor_ticks;
    std::int64_t quality_code_bps = 8000;
};

struct Task {
    std::string task_id;
    std::string client_task_id;
    std::string account_id;
    std::string kind = "CODE_EVAL";
    std::string workload_id;
    std::int64_t target_count = 0;
    std::int64_t completed_count = 0;
    std::int64_t late_count = 0;
    Money budget_u = 0;
    Money spent_u = 0;
    Money committed_u = 0;
    TsMs deadline_ms = 0;
    std::int64_t plan_version = 1;
    TaskState state = TaskState::CREATED;
    std::string policy = "DEADLINE";
    std::int64_t quality_min_bps = 7800;
    bool allow_external = false;
    bool allow_switch = false;
    std::int64_t max_parallel = 2;
    Lots max_child_lots = 5;
    std::int64_t slippage_bps = 200;
    std::optional<Tick> max_price_ticks;
    bool auto_sell_surplus = false;
    std::vector<std::string> allowed_instruments;
    std::vector<std::string> allowed_external_models;
    std::string last_reason;

    bool is_terminal() const {
        return state == TaskState::COMPLETED || state == TaskState::PARTIAL ||
               state == TaskState::FAILED || state == TaskState::CANCELLED;
    }

    bool accepts_new_orders() const {
        return !is_terminal() && state != TaskState::DRAINING;
    }
};

struct Reservation {
    std::string reservation_id;
    std::string account_id;
    std::string task_id;
    std::string item_id;
    std::int64_t attempt = 1;
    ReservationSource source = ReservationSource::INTERNAL;
    std::optional<std::string> instrument_id;
    std::string endpoint_id;
    std::string quote_id;
    Credits reserved_ic = 0;
    Money reserved_u = 0;
    std::int64_t input_upper = 0;
    std::int64_t output_cap = 0;
    TsMs expires_at_ms = 0;
    ReservationState state = ReservationState::RESERVED;

    // Settlement audit snapshot for idempotent duplicate receipt checking
    std::string settled_receipt_id;
    std::int64_t settled_total_input = 0;
    std::int64_t settled_cached_input = 0;
    std::int64_t settled_output_tokens = 0;
    Credits settled_used_ic = 0;
    Credits settled_released_ic = 0;
    Credits settled_expired_ic = 0;
    Money settled_charged_u = 0;
    std::string settled_result_json;
};

struct Trade {
    std::string trade_id;
    std::string instrument_id;
    std::string buy_order_id;
    std::string sell_order_id;
    std::string buyer_account_id;
    std::string seller_account_id;
    Tick px_ticks = 0;
    Lots qty_lots = 0;
    Money turnover_u = 0;
    std::string aggressor;  // "BUY", "SELL", "AUCTION"
    std::optional<std::string> auction_id;
    TsMs ts_ms = 0;
    Seq seq = 0;
};

}  // namespace tokenx
