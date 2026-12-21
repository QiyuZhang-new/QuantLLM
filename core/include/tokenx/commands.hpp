#pragma once

#include <optional>
#include <string>
#include <variant>
#include <vector>
#include "tokenx/types.hpp"

namespace tokenx {

struct RiskConfig {
    Lots max_qty_lots = 100;
    std::int64_t max_open_orders_per_account = 64;
    Tick max_price_ticks = 100000;
    std::int64_t max_pending_commands = 8192;
    std::int64_t max_commands_per_second = 50;
    std::int64_t max_reservations_per_account = 16;
};

struct InstrumentDef {
    std::string id;
    std::string model;
    std::string meter_version = "meter-v1";
    std::string service_tier = "STANDARD";
    TsMs start_ms = 0;
    TsMs expiry_ms = 0;
    Credits lot_ic = 1000;
    Money tick_size_u = 100;
    Tick ref_ticks = 100;
    std::int64_t quality_code_bps = 8000;
};

struct InitRunCmd {
    MarketMode market_mode = MarketMode::HYBRID;
    Credits lot_ic = 1000;
    Money tick_size_u = 100;
    std::int64_t fee_bps = 0;
    RiskConfig risk;
    std::vector<InstrumentDef> instruments;
};

struct IssueQuotaCmd {
    std::string account_id;
    std::string role = "trader";
    Money cash_u = 0;
    std::string instrument_id;
    Credits qty_ic = 0;
    Money subscription_cost_u = 0;
};

struct SetAccountStatusCmd {
    std::string account_id;
    bool active = true;
};

struct OpenAuctionCmd {
    std::string instrument_id;
    std::string auction_id;
    std::optional<Tick> anchor_override_ticks;
};

struct ClearAuctionCmd {
    std::string instrument_id;
    std::string auction_id;
    MarketPhase next_phase = MarketPhase::CLOB;
};

struct ExpireInstrumentCmd {
    std::string instrument_id;
};

struct PlaceOrderCmd {
    std::string account_id;
    std::string client_order_id;
    std::string instrument_id;
    Side side = Side::BUY;
    OrderType type = OrderType::LIMIT;
    TimeInForce tif = TimeInForce::GTC;
    bool post_only = false;
    Tick price_ticks = 0;
    Lots qty_lots = 0;
    std::optional<std::string> task_id;
    std::optional<std::string> decision_id;
    std::optional<std::int64_t> plan_version;
};

struct CancelOrderCmd {
    std::string account_id;
    std::string order_id;
    std::string reason = "USER_CANCEL";
};

struct ReplaceOrderCmd {
    std::string account_id;
    std::string old_order_id;
    PlaceOrderCmd new_order;
};

struct CreateTaskCmd {
    std::string task_id;
    std::string client_task_id;
    std::string account_id;
    std::string kind = "CODE_EVAL";
    std::string workload_id;
    std::int64_t target_count = 1;
    Money budget_u = 0;
    TsMs deadline_ms = 0;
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
};

struct StopTaskCmd {
    std::string account_id;
    std::string task_id;
    std::string reason = "USER_STOP";
    TaskState target_state = TaskState::DRAINING;
    std::optional<std::int64_t> completed_count;
    std::optional<std::int64_t> late_count;
};

struct SetPlanCmd {
    std::string account_id;
    std::string task_id;
    std::int64_t plan_version = 1;
    TaskState state = TaskState::PLANNING;
    std::string reason_code = "PLAN_UPDATED";
};

struct ReserveCallCmd {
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
};

struct MarkDispatchedCmd {
    std::string reservation_id;
    std::string endpoint_id;
};

struct SettleCallCmd {
    std::string reservation_id;
    std::string receipt_id;
    std::string endpoint_id;
    std::int64_t attempt = 1;
    std::int64_t total_input = 0;
    std::int64_t cached_input = 0;
    std::int64_t output_tokens = 0;
    Money actual_u = 0;
    bool is_late = false;
    bool passed = true;
};

struct FailCallCmd {
    std::string reservation_id;
    std::string receipt_id;
    bool not_executed = true;
    bool unknown_outcome = false;
    std::string reason = "PROVIDER_ERROR";
};

struct ReconcileCallCmd {
    std::string reservation_id;
    std::string operator_id;
    Credits used_ic = 0;
    Money actual_u = 0;
    std::string reason = "OPERATOR_RECONCILE";
};

struct ApplyQuoteCmd {
    std::string source;
    std::string instrument_id;
    std::optional<Tick> ref_ticks;
    std::string quote_id;
    TsMs effective_ms = 0;
    std::string payload_json = "{}";
};

struct ApplyShockCmd {
    std::string shock_id;
    std::string kind;
    std::string target_id;
    TsMs effective_ms = 0;
    std::optional<TsMs> duration_ms;
    std::string params_json = "{}";
};

struct EndShockCmd {
    std::string shock_id;
    TsMs effective_ms = 0;
};

struct RecordDecisionCmd {
    std::string decision_id;
    std::string strategy_id;
    std::string account_id;
    Seq observed_seq = 0;
    std::string reason_code;
    std::string features_json = "{}";
    std::string intent_ids_json = "[]";
};

struct SetStrategyCmd {
    std::string strategy_id;
    std::string account_id;
    bool enabled = true;
    std::string params_json = "{}";
    bool cancel_open_orders = true;
};

using CommandPayload = std::variant<
    InitRunCmd,
    IssueQuotaCmd,
    SetAccountStatusCmd,
    OpenAuctionCmd,
    ClearAuctionCmd,
    ExpireInstrumentCmd,
    PlaceOrderCmd,
    CancelOrderCmd,
    ReplaceOrderCmd,
    CreateTaskCmd,
    StopTaskCmd,
    SetPlanCmd,
    ReserveCallCmd,
    MarkDispatchedCmd,
    SettleCallCmd,
    FailCallCmd,
    ReconcileCallCmd,
    ApplyQuoteCmd,
    ApplyShockCmd,
    EndShockCmd,
    RecordDecisionCmd,
    SetStrategyCmd
>;

struct CommandEnvelope {
    Seq cmd_seq = 0;
    TsMs ts_ms = 0;
    std::string run_id;
    std::string command_id;
    std::string actor_id;
    std::string actor_role = "internal";
    CommandPayload payload;
};

}  // namespace tokenx
