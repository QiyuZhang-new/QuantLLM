#pragma once

#include <map>
#include <optional>
#include <set>
#include <string>
#include <vector>
#include "tokenx/book.hpp"
#include "tokenx/commands.hpp"
#include "tokenx/events.hpp"
#include "tokenx/ledger.hpp"
#include "tokenx/matching.hpp"
#include "tokenx/risk.hpp"
#include "tokenx/task.hpp"
#include "tokenx/types.hpp"

namespace tokenx {

struct StrategyRecord {
    std::string strategy_id;
    std::string account_id;
    bool enabled = true;
    std::int64_t version = 1;
    std::string params_json = "{}";
};

struct ShockRecord {
    std::string shock_id;
    std::string kind;
    std::string target_id;
    TsMs effective_ms = 0;
    std::optional<TsMs> duration_ms;
    std::string params_json = "{}";
    bool active = true;
    Seq start_seq = 0;
    std::optional<Seq> end_seq;
};

class Engine {
public:
    Engine() = default;

    ApplyResult apply(const CommandEnvelope& cmd);

    // Deterministic canonical SHA-256 digest of complete domain state
    std::string state_digest() const;

    // Canonical JSON snapshot & lossless restore (rebuilds all book indices)
    std::string snapshot_json() const;
    bool restore_json(const std::string& json_str, std::string& err);

    // Full invariant check across ledger, books, orders, tasks, reservations
    std::optional<std::string> check_all_invariants() const;

    // Read-only state inspection helpers (used by bindings & tests)
    std::string book_snapshot_json(const std::string& instrument_id, std::size_t depth = 10) const;
    std::string account_balances_json(const std::string& account_id) const;
    std::string all_accounts_json() const;
    std::string instruments_json() const;
    std::string order_json(const std::string& order_id) const;
    std::string task_json(const std::string& task_id) const;
    std::string reservation_json(const std::string& reservation_id) const;
    std::string audit_summary_json() const;

    bool is_initialized() const { return initialized_; }
    bool is_halted_fatal() const { return halted_fatal_; }
    Seq last_seq() const { return last_seq_; }
    Seq last_cmd_seq() const { return last_cmd_seq_; }
    const std::string& run_id() const { return run_id_; }

private:
    bool initialized_ = false;
    bool halted_fatal_ = false;
    std::string run_id_;
    MarketMode market_mode_ = MarketMode::HYBRID;
    Credits lot_ic_ = 1000;
    Money tick_size_u_ = 100;
    std::int64_t fee_bps_ = 0;
    RiskConfig risk_;

    Seq last_seq_ = 0;
    Seq last_cmd_seq_ = 0;
    std::int64_t next_order_num_ = 1;
    std::int64_t next_trade_num_ = 1;

    Ledger ledger_;
    std::map<std::string, Instrument> instruments_;
    std::map<std::string, OrderBook> books_;
    std::map<std::string, Order> orders_;
    std::map<std::pair<std::string, std::string>, std::string> client_order_index_;  // (account, client_order_id) -> order_id
    std::map<std::string, Task> tasks_;
    std::map<std::string, Reservation> reservations_;
    std::map<std::string, StrategyRecord> strategies_;
    std::map<std::string, ShockRecord> shocks_;
    RateLimiterState rate_limiter_;

    // Command handlers
    ApplyResult handle_init_run(const CommandEnvelope& env, const InitRunCmd& cmd);
    ApplyResult handle_issue_quota(const CommandEnvelope& env, const IssueQuotaCmd& cmd);
    ApplyResult handle_set_account_status(const CommandEnvelope& env, const SetAccountStatusCmd& cmd);
    ApplyResult handle_open_auction(const CommandEnvelope& env, const OpenAuctionCmd& cmd);
    ApplyResult handle_clear_auction(const CommandEnvelope& env, const ClearAuctionCmd& cmd);
    ApplyResult handle_expire_instrument(const CommandEnvelope& env, const ExpireInstrumentCmd& cmd);
    ApplyResult handle_place_order(const CommandEnvelope& env, const PlaceOrderCmd& cmd);
    ApplyResult handle_cancel_order(const CommandEnvelope& env, const CancelOrderCmd& cmd);
    ApplyResult handle_replace_order(const CommandEnvelope& env, const ReplaceOrderCmd& cmd);
    ApplyResult handle_create_task(const CommandEnvelope& env, const CreateTaskCmd& cmd);
    ApplyResult handle_stop_task(const CommandEnvelope& env, const StopTaskCmd& cmd);
    ApplyResult handle_set_plan(const CommandEnvelope& env, const SetPlanCmd& cmd);
    ApplyResult handle_reserve_call(const CommandEnvelope& env, const ReserveCallCmd& cmd);
    ApplyResult handle_mark_dispatched(const CommandEnvelope& env, const MarkDispatchedCmd& cmd);
    ApplyResult handle_settle_call(const CommandEnvelope& env, const SettleCallCmd& cmd);
    ApplyResult handle_fail_call(const CommandEnvelope& env, const FailCallCmd& cmd);
    ApplyResult handle_reconcile_call(const CommandEnvelope& env, const ReconcileCallCmd& cmd);
    ApplyResult handle_apply_quote(const CommandEnvelope& env, const ApplyQuoteCmd& cmd);
    ApplyResult handle_apply_shock(const CommandEnvelope& env, const ApplyShockCmd& cmd);
    ApplyResult handle_end_shock(const CommandEnvelope& env, const EndShockCmd& cmd);
    ApplyResult handle_record_decision(const CommandEnvelope& env, const RecordDecisionCmd& cmd);
    ApplyResult handle_set_strategy(const CommandEnvelope& env, const SetStrategyCmd& cmd);

    // Helpers
    ApplyResult reject(const CommandEnvelope& env, const std::string& code, const std::string& message,
                       const std::string& details_json = "{}");
    Event make_event(const CommandEnvelope& env, const std::string& kind, const std::string& payload_json);
    void append_ledger_and_balance_events(const CommandEnvelope& env, const LedgerOverlay& ov,
                                          std::vector<Event>& events);
    void append_book_delta_events(const CommandEnvelope& env,
                                  const std::map<std::tuple<std::string, Side, Tick>, Lots>& changed_levels,
                                  std::vector<Event>& events);
    void verify_post_commit(ApplyResult& res);

    // Core transactional CLOB/FBA order execution shared by PlaceOrder and ReplaceOrder
    ApplyResult execute_order_tx(const CommandEnvelope& env, const PlaceOrderCmd& cmd,
                                 const std::optional<std::string>& replace_old_order_id);

    // Helper for counting active reservations of an account
    std::int64_t count_active_reservations(const std::string& account_id) const;
    // Helper to check if (task_id, item_id) already has an active/pending reservation
    bool has_pending_item_reservation(const std::string& task_id, const std::string& item_id) const;
};

}  // namespace tokenx
