#pragma once

#include <map>
#include <optional>
#include <set>
#include <string>
#include <utility>
#include <vector>
#include "tokenx/types.hpp"

namespace tokenx {

struct Account {
    std::string account_id;
    std::string role = "trader";
    Money cash_free_u = 0;
    Money cash_order_u = 0;
    Money cash_call_u = 0;
    bool active = true;
    Money subscription_cost_u = 0;

    Money cash_total_u() const { return cash_free_u + cash_order_u + cash_call_u; }
};

struct Position {
    std::string account_id;
    std::string instrument_id;
    Credits free_ic = 0;
    Credits order_ic = 0;
    Credits call_ic = 0;
    Credits used_ic = 0;
    Credits expired_ic = 0;

    Credits total_ic() const { return free_ic + order_ic + call_ic + used_ic + expired_ic; }
};

struct JournalEntry {
    std::string posting_id;
    std::string owner;   // account_id or ISSUER / CONSUMED / EXPIRED / EXTERNAL_PROVIDER
    std::string asset;   // "CASH" or instrument_id
    std::string bucket;  // free / order / call / used / expired / system
    std::int64_t delta = 0;
    std::int64_t before = 0;
    std::int64_t after = 0;
    std::string reason;
    std::string ref_id;
};

class Ledger {
public:
    std::map<std::string, Account> accounts;
    std::map<std::pair<std::string, std::string>, Position> positions;
    Money initial_cash_u = 0;
    Money supplier_paid_u = 0;
    std::map<std::string, Credits> issued_ic;
    std::int64_t next_posting_id = 1;

    Account& ensure_account(const std::string& account_id, const std::string& role = "trader");
    const Account* find_account(const std::string& account_id) const;
    Position& ensure_position(const std::string& account_id, const std::string& instrument_id);
    const Position* find_position(const std::string& account_id, const std::string& instrument_id) const;
};

// Touched-key transactional overlay over Ledger so failed plans discard zero-cost without copying full state.
class LedgerOverlay {
public:
    explicit LedgerOverlay(Ledger& base)
        : base_(base),
          initial_cash_u_(base.initial_cash_u),
          supplier_paid_u_(base.supplier_paid_u),
          issued_ic_delta_(),
          next_posting_id_(base.next_posting_id) {}

    Account& get_account(const std::string& account_id, const std::string& role = "trader");
    const Account* find_account(const std::string& account_id) const;
    Position& get_position(const std::string& account_id, const std::string& instrument_id);
    const Position* find_position(const std::string& account_id, const std::string& instrument_id) const;

    bool issue_cash(const std::string& account_id, const std::string& role, Money amount_u,
                    Money subscription_cost_u, const std::string& ref_id, std::string& err);
    bool issue_ic(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                  const std::string& ref_id, std::string& err);

    bool hold_cash_order(const std::string& account_id, Money amount_u, const std::string& ref_id, std::string& err);
    bool release_cash_order(const std::string& account_id, Money amount_u, const std::string& reason,
                            const std::string& ref_id, std::string& err);
    bool hold_ic_order(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                       const std::string& ref_id, std::string& err);
    bool release_ic_order(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                          const std::string& reason, const std::string& ref_id, std::string& err);

    bool settle_trade(const std::string& buyer_id, const std::string& seller_id,
                      const std::string& instrument_id, Money held_u, Money fill_u, Credits qty_ic,
                      const std::string& trade_id, std::string& err);

    bool reserve_ic_call(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                         const std::string& res_id, std::string& err);
    bool settle_ic_call(const std::string& account_id, const std::string& instrument_id, Credits reserved_ic,
                        Credits used_ic, bool instrument_expired, const std::string& res_id, std::string& err);
    bool release_ic_call(const std::string& account_id, const std::string& instrument_id, Credits reserved_ic,
                         bool to_expired, const std::string& reason, const std::string& res_id, std::string& err);

    bool reserve_cash_call(const std::string& account_id, Money reserved_u, const std::string& res_id, std::string& err);
    bool settle_cash_call(const std::string& account_id, Money reserved_u, Money actual_u,
                          const std::string& res_id, std::string& err);
    bool release_cash_call(const std::string& account_id, Money reserved_u, const std::string& reason,
                           const std::string& res_id, std::string& err);

    bool expire_free_ic(const std::string& account_id, const std::string& instrument_id,
                        const std::string& ref_id, Credits& expired_out, std::string& err);

    // Commit overlay back to base Ledger atomically
    void commit();

    const std::vector<JournalEntry>& entries() const { return entries_; }
    const std::set<std::string>& touched_accounts() const { return touched_accounts_; }
    const std::set<std::pair<std::string, std::string>>& touched_positions() const { return touched_positions_; }

private:
    std::string alloc_posting_id();
    void push_entry(const std::string& pid, const std::string& owner, const std::string& asset,
                    const std::string& bucket, std::int64_t delta, std::int64_t before, std::int64_t after,
                    const std::string& reason, const std::string& ref_id);

    Ledger& base_;
    std::map<std::string, Account> accounts_ov_;
    std::map<std::pair<std::string, std::string>, Position> positions_ov_;
    Money initial_cash_u_;
    Money supplier_paid_u_;
    std::map<std::string, Credits> issued_ic_delta_;
    std::int64_t next_posting_id_;
    std::vector<JournalEntry> entries_;
    std::set<std::string> touched_accounts_;
    std::set<std::pair<std::string, std::string>> touched_positions_;
};

}  // namespace tokenx
