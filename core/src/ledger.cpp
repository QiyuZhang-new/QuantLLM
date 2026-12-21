#include "tokenx/ledger.hpp"

namespace tokenx {

Account& Ledger::ensure_account(const std::string& account_id, const std::string& role) {
    auto it = accounts.find(account_id);
    if (it == accounts.end()) {
        Account acc;
        acc.account_id = account_id;
        acc.role = role;
        it = accounts.emplace(account_id, std::move(acc)).first;
    }
    return it->second;
}

const Account* Ledger::find_account(const std::string& account_id) const {
    auto it = accounts.find(account_id);
    return it == accounts.end() ? nullptr : &it->second;
}

Position& Ledger::ensure_position(const std::string& account_id, const std::string& instrument_id) {
    auto key = std::make_pair(account_id, instrument_id);
    auto it = positions.find(key);
    if (it == positions.end()) {
        Position pos;
        pos.account_id = account_id;
        pos.instrument_id = instrument_id;
        it = positions.emplace(key, std::move(pos)).first;
    }
    return it->second;
}

const Position* Ledger::find_position(const std::string& account_id, const std::string& instrument_id) const {
    auto it = positions.find(std::make_pair(account_id, instrument_id));
    return it == positions.end() ? nullptr : &it->second;
}

// --- LedgerOverlay ---

Account& LedgerOverlay::get_account(const std::string& account_id, const std::string& role) {
    auto it = accounts_ov_.find(account_id);
    if (it != accounts_ov_.end()) return it->second;
    const Account* base_acc = base_.find_account(account_id);
    if (base_acc) {
        it = accounts_ov_.emplace(account_id, *base_acc).first;
    } else {
        Account acc;
        acc.account_id = account_id;
        acc.role = role;
        it = accounts_ov_.emplace(account_id, std::move(acc)).first;
    }
    return it->second;
}

const Account* LedgerOverlay::find_account(const std::string& account_id) const {
    auto it = accounts_ov_.find(account_id);
    if (it != accounts_ov_.end()) return &it->second;
    return base_.find_account(account_id);
}

Position& LedgerOverlay::get_position(const std::string& account_id, const std::string& instrument_id) {
    auto key = std::make_pair(account_id, instrument_id);
    auto it = positions_ov_.find(key);
    if (it != positions_ov_.end()) return it->second;
    const Position* base_pos = base_.find_position(account_id, instrument_id);
    if (base_pos) {
        it = positions_ov_.emplace(key, *base_pos).first;
    } else {
        Position pos;
        pos.account_id = account_id;
        pos.instrument_id = instrument_id;
        it = positions_ov_.emplace(key, std::move(pos)).first;
    }
    return it->second;
}

const Position* LedgerOverlay::find_position(const std::string& account_id, const std::string& instrument_id) const {
    auto key = std::make_pair(account_id, instrument_id);
    auto it = positions_ov_.find(key);
    if (it != positions_ov_.end()) return &it->second;
    return base_.find_position(account_id, instrument_id);
}

std::string LedgerOverlay::alloc_posting_id() {
    return format_id("p-", next_posting_id_++);
}

void LedgerOverlay::push_entry(const std::string& pid, const std::string& owner, const std::string& asset,
                               const std::string& bucket, std::int64_t delta, std::int64_t before,
                               std::int64_t after, const std::string& reason, const std::string& ref_id) {
    if (delta == 0) return;
    entries_.push_back(JournalEntry{pid, owner, asset, bucket, delta, before, after, reason, ref_id});
}

bool LedgerOverlay::issue_cash(const std::string& account_id, const std::string& role, Money amount_u,
                               Money subscription_cost_u, const std::string& ref_id, std::string& err) {
    if (amount_u < 0 || subscription_cost_u < 0) {
        err = "BAD_AMOUNT";
        return false;
    }
    Account& acc = get_account(account_id, role);
    if (subscription_cost_u > 0) {
        Money next_sub = 0;
        if (!safe_add(acc.subscription_cost_u, subscription_cost_u, next_sub)) {
            err = "NUMERIC_OVERFLOW";
            return false;
        }
        acc.subscription_cost_u = next_sub;
    }
    if (amount_u == 0) {
        touched_accounts_.insert(account_id);
        return true;
    }
    Money next_free = 0, next_init = 0;
    if (!safe_add(acc.cash_free_u, amount_u, next_free) || !safe_add(initial_cash_u_, amount_u, next_init)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    Money sys_before = -initial_cash_u_;
    Money sys_after = -next_init;
    push_entry(pid, "ISSUER", "CASH", "system", -amount_u, sys_before, sys_after, "FUND_ACCOUNT", ref_id);
    push_entry(pid, account_id, "CASH", "free", amount_u, acc.cash_free_u, next_free, "FUND_ACCOUNT", ref_id);
    acc.cash_free_u = next_free;
    initial_cash_u_ = next_init;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::issue_ic(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                             const std::string& ref_id, std::string& err) {
    if (qty_ic < 0) {
        err = "BAD_QTY";
        return false;
    }
    if (qty_ic == 0) {
        get_position(account_id, instrument_id);
        touched_positions_.insert({account_id, instrument_id});
        return true;
    }
    Position& pos = get_position(account_id, instrument_id);
    Credits base_issued = 0;
    auto bit = base_.issued_ic.find(instrument_id);
    if (bit != base_.issued_ic.end()) base_issued = bit->second;
    Credits cur_issued = base_issued + issued_ic_delta_[instrument_id];

    Credits next_free = 0, next_issued = 0;
    if (!safe_add(pos.free_ic, qty_ic, next_free) || !safe_add(cur_issued, qty_ic, next_issued)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, "ISSUER", instrument_id, "system", -qty_ic, -cur_issued, -next_issued, "ISSUE_QUOTA", ref_id);
    push_entry(pid, account_id, instrument_id, "free", qty_ic, pos.free_ic, next_free, "ISSUE_QUOTA", ref_id);
    pos.free_ic = next_free;
    issued_ic_delta_[instrument_id] += qty_ic;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::hold_cash_order(const std::string& account_id, Money amount_u, const std::string& ref_id,
                                    std::string& err) {
    if (amount_u <= 0) {
        err = "BAD_AMOUNT";
        return false;
    }
    Account& acc = get_account(account_id);
    if (acc.cash_free_u < amount_u) {
        err = "NO_CASH";
        return false;
    }
    Money next_free = 0, next_order = 0;
    if (!safe_sub(acc.cash_free_u, amount_u, next_free) || !safe_add(acc.cash_order_u, amount_u, next_order)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, "CASH", "free", -amount_u, acc.cash_free_u, next_free, "ORDER_HOLD", ref_id);
    push_entry(pid, account_id, "CASH", "order", amount_u, acc.cash_order_u, next_order, "ORDER_HOLD", ref_id);
    acc.cash_free_u = next_free;
    acc.cash_order_u = next_order;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::release_cash_order(const std::string& account_id, Money amount_u, const std::string& reason,
                                       const std::string& ref_id, std::string& err) {
    if (amount_u == 0) return true;
    if (amount_u < 0) {
        err = "BAD_AMOUNT";
        return false;
    }
    Account& acc = get_account(account_id);
    if (acc.cash_order_u < amount_u) {
        err = "INVARIANT_ORDER_HOLD";
        return false;
    }
    Money next_order = 0, next_free = 0;
    if (!safe_sub(acc.cash_order_u, amount_u, next_order) || !safe_add(acc.cash_free_u, amount_u, next_free)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, "CASH", "order", -amount_u, acc.cash_order_u, next_order, reason, ref_id);
    push_entry(pid, account_id, "CASH", "free", amount_u, acc.cash_free_u, next_free, reason, ref_id);
    acc.cash_order_u = next_order;
    acc.cash_free_u = next_free;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::hold_ic_order(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                                  const std::string& ref_id, std::string& err) {
    if (qty_ic <= 0) {
        err = "BAD_QTY";
        return false;
    }
    Position& pos = get_position(account_id, instrument_id);
    if (pos.free_ic < qty_ic) {
        err = "NO_CREDIT";
        return false;
    }
    Credits next_free = 0, next_order = 0;
    if (!safe_sub(pos.free_ic, qty_ic, next_free) || !safe_add(pos.order_ic, qty_ic, next_order)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, instrument_id, "free", -qty_ic, pos.free_ic, next_free, "ORDER_HOLD", ref_id);
    push_entry(pid, account_id, instrument_id, "order", qty_ic, pos.order_ic, next_order, "ORDER_HOLD", ref_id);
    pos.free_ic = next_free;
    pos.order_ic = next_order;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::release_ic_order(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                                     const std::string& reason, const std::string& ref_id, std::string& err) {
    if (qty_ic == 0) return true;
    if (qty_ic < 0) {
        err = "BAD_QTY";
        return false;
    }
    Position& pos = get_position(account_id, instrument_id);
    if (pos.order_ic < qty_ic) {
        err = "INVARIANT_IC_HOLD";
        return false;
    }
    Credits next_order = 0, next_free = 0;
    if (!safe_sub(pos.order_ic, qty_ic, next_order) || !safe_add(pos.free_ic, qty_ic, next_free)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, instrument_id, "order", -qty_ic, pos.order_ic, next_order, reason, ref_id);
    push_entry(pid, account_id, instrument_id, "free", qty_ic, pos.free_ic, next_free, reason, ref_id);
    pos.order_ic = next_order;
    pos.free_ic = next_free;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::settle_trade(const std::string& buyer_id, const std::string& seller_id,
                                 const std::string& instrument_id, Money held_u, Money fill_u, Credits qty_ic,
                                 const std::string& trade_id, std::string& err) {
    if (fill_u < 0 || held_u < fill_u || qty_ic <= 0) {
        err = "INVARIANT_TRADE_SETTLE";
        return false;
    }
    Money refund_u = held_u - fill_u;
    Account& buyer = get_account(buyer_id);
    Account& seller = get_account(seller_id);
    Position& bpos = get_position(buyer_id, instrument_id);
    Position& spos = get_position(seller_id, instrument_id);

    if (buyer.cash_order_u < held_u || spos.order_ic < qty_ic) {
        err = "INVARIANT_TRADE_HOLD";
        return false;
    }
    Money b_next_order = 0, b_next_free = 0, s_next_free = 0;
    Credits s_next_order_ic = 0, b_next_free_ic = 0;
    if (!safe_sub(buyer.cash_order_u, held_u, b_next_order) ||
        !safe_add(buyer.cash_free_u, refund_u, b_next_free) ||
        !safe_add(seller.cash_free_u, fill_u, s_next_free) ||
        !safe_sub(spos.order_ic, qty_ic, s_next_order_ic) ||
        !safe_add(bpos.free_ic, qty_ic, b_next_free_ic)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }

    // Cash leg (sums to 0: -held_u + refund_u + fill_u = 0)
    std::string pid_cash = alloc_posting_id();
    push_entry(pid_cash, buyer_id, "CASH", "order", -held_u, buyer.cash_order_u, b_next_order, "TRADE_SETTLE", trade_id);
    if (refund_u > 0) {
        push_entry(pid_cash, buyer_id, "CASH", "free", refund_u, buyer.cash_free_u, b_next_free, "PRICE_IMPROVEMENT", trade_id);
    }
    push_entry(pid_cash, seller_id, "CASH", "free", fill_u, seller.cash_free_u, s_next_free, "TRADE_SETTLE", trade_id);

    // IC leg (sums to 0: -qty_ic + qty_ic = 0)
    std::string pid_ic = alloc_posting_id();
    push_entry(pid_ic, seller_id, instrument_id, "order", -qty_ic, spos.order_ic, s_next_order_ic, "TRADE_SETTLE", trade_id);
    push_entry(pid_ic, buyer_id, instrument_id, "free", qty_ic, bpos.free_ic, b_next_free_ic, "TRADE_SETTLE", trade_id);

    buyer.cash_order_u = b_next_order;
    buyer.cash_free_u = b_next_free;
    seller.cash_free_u = s_next_free;
    spos.order_ic = s_next_order_ic;
    bpos.free_ic = b_next_free_ic;

    touched_accounts_.insert(buyer_id);
    touched_accounts_.insert(seller_id);
    touched_positions_.insert({buyer_id, instrument_id});
    touched_positions_.insert({seller_id, instrument_id});
    return true;
}

bool LedgerOverlay::reserve_ic_call(const std::string& account_id, const std::string& instrument_id, Credits qty_ic,
                                    const std::string& res_id, std::string& err) {
    if (qty_ic < 0) {
        err = "BAD_QTY";
        return false;
    }
    if (qty_ic == 0) return true;
    Position& pos = get_position(account_id, instrument_id);
    if (pos.free_ic < qty_ic) {
        err = "NO_CREDIT";
        return false;
    }
    Credits next_free = 0, next_call = 0;
    if (!safe_sub(pos.free_ic, qty_ic, next_free) || !safe_add(pos.call_ic, qty_ic, next_call)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, instrument_id, "free", -qty_ic, pos.free_ic, next_free, "CALL_RESERVE", res_id);
    push_entry(pid, account_id, instrument_id, "call", qty_ic, pos.call_ic, next_call, "CALL_RESERVE", res_id);
    pos.free_ic = next_free;
    pos.call_ic = next_call;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::settle_ic_call(const std::string& account_id, const std::string& instrument_id, Credits reserved_ic,
                                   Credits used_ic, bool instrument_expired, const std::string& res_id,
                                   std::string& err) {
    if (reserved_ic < 0 || used_ic < 0 || used_ic > reserved_ic) {
        err = "OVER_USAGE";
        return false;
    }
    Position& pos = get_position(account_id, instrument_id);
    if (pos.call_ic < reserved_ic) {
        err = "INVARIANT_CALL_IC";
        return false;
    }
    Credits rem_ic = reserved_ic - used_ic;
    Credits next_call = 0, next_used = 0, next_rem_bucket = 0;
    if (!safe_sub(pos.call_ic, reserved_ic, next_call) || !safe_add(pos.used_ic, used_ic, next_used)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    if (instrument_expired) {
        if (!safe_add(pos.expired_ic, rem_ic, next_rem_bucket)) {
            err = "NUMERIC_OVERFLOW";
            return false;
        }
    } else {
        if (!safe_add(pos.free_ic, rem_ic, next_rem_bucket)) {
            err = "NUMERIC_OVERFLOW";
            return false;
        }
    }
    if (reserved_ic > 0) {
        std::string pid = alloc_posting_id();
        push_entry(pid, account_id, instrument_id, "call", -reserved_ic, pos.call_ic, next_call, "CALL_SETTLE", res_id);
        if (used_ic > 0) {
            push_entry(pid, account_id, instrument_id, "used", used_ic, pos.used_ic, next_used, "CALL_CONSUME", res_id);
        }
        if (rem_ic > 0) {
            if (instrument_expired) {
                push_entry(pid, account_id, instrument_id, "expired", rem_ic, pos.expired_ic, next_rem_bucket,
                           "CALL_REFUND_EXPIRED", res_id);
            } else {
                push_entry(pid, account_id, instrument_id, "free", rem_ic, pos.free_ic, next_rem_bucket,
                           "CALL_REFUND", res_id);
            }
        }
    }
    pos.call_ic = next_call;
    pos.used_ic = next_used;
    if (instrument_expired) {
        pos.expired_ic = next_rem_bucket;
    } else {
        pos.free_ic = next_rem_bucket;
    }
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::release_ic_call(const std::string& account_id, const std::string& instrument_id, Credits reserved_ic,
                                    bool to_expired, const std::string& reason, const std::string& res_id,
                                    std::string& err) {
    if (reserved_ic == 0) return true;
    if (reserved_ic < 0) {
        err = "BAD_QTY";
        return false;
    }
    Position& pos = get_position(account_id, instrument_id);
    if (pos.call_ic < reserved_ic) {
        err = "INVARIANT_CALL_IC";
        return false;
    }
    Credits next_call = 0, next_dst = 0;
    if (!safe_sub(pos.call_ic, reserved_ic, next_call)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    if (to_expired) {
        if (!safe_add(pos.expired_ic, reserved_ic, next_dst)) {
            err = "NUMERIC_OVERFLOW";
            return false;
        }
    } else {
        if (!safe_add(pos.free_ic, reserved_ic, next_dst)) {
            err = "NUMERIC_OVERFLOW";
            return false;
        }
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, instrument_id, "call", -reserved_ic, pos.call_ic, next_call, reason, res_id);
    if (to_expired) {
        push_entry(pid, account_id, instrument_id, "expired", reserved_ic, pos.expired_ic, next_dst, reason, res_id);
        pos.expired_ic = next_dst;
    } else {
        push_entry(pid, account_id, instrument_id, "free", reserved_ic, pos.free_ic, next_dst, reason, res_id);
        pos.free_ic = next_dst;
    }
    pos.call_ic = next_call;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

bool LedgerOverlay::reserve_cash_call(const std::string& account_id, Money reserved_u, const std::string& res_id,
                                      std::string& err) {
    if (reserved_u < 0) {
        err = "BAD_AMOUNT";
        return false;
    }
    if (reserved_u == 0) return true;
    Account& acc = get_account(account_id);
    if (acc.cash_free_u < reserved_u) {
        err = "NO_CASH";
        return false;
    }
    Money next_free = 0, next_call = 0;
    if (!safe_sub(acc.cash_free_u, reserved_u, next_free) || !safe_add(acc.cash_call_u, reserved_u, next_call)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, "CASH", "free", -reserved_u, acc.cash_free_u, next_free, "EXT_CALL_RESERVE", res_id);
    push_entry(pid, account_id, "CASH", "call", reserved_u, acc.cash_call_u, next_call, "EXT_CALL_RESERVE", res_id);
    acc.cash_free_u = next_free;
    acc.cash_call_u = next_call;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::settle_cash_call(const std::string& account_id, Money reserved_u, Money actual_u,
                                     const std::string& res_id, std::string& err) {
    if (reserved_u < 0 || actual_u < 0 || actual_u > reserved_u) {
        err = "OVER_USAGE";
        return false;
    }
    Account& acc = get_account(account_id);
    if (acc.cash_call_u < reserved_u) {
        err = "INVARIANT_CALL_CASH";
        return false;
    }
    Money refund_u = reserved_u - actual_u;
    Money next_call = 0, next_free = 0, next_sup = 0;
    if (!safe_sub(acc.cash_call_u, reserved_u, next_call) ||
        !safe_add(acc.cash_free_u, refund_u, next_free) ||
        !safe_add(supplier_paid_u_, actual_u, next_sup)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    if (reserved_u > 0) {
        std::string pid = alloc_posting_id();
        push_entry(pid, account_id, "CASH", "call", -reserved_u, acc.cash_call_u, next_call, "EXT_CALL_SETTLE", res_id);
        if (actual_u > 0) {
            push_entry(pid, "EXTERNAL_PROVIDER", "CASH", "system", actual_u, supplier_paid_u_, next_sup,
                       "EXT_PROVIDER_PAY", res_id);
        }
        if (refund_u > 0) {
            push_entry(pid, account_id, "CASH", "free", refund_u, acc.cash_free_u, next_free, "EXT_CALL_REFUND", res_id);
        }
    }
    acc.cash_call_u = next_call;
    acc.cash_free_u = next_free;
    supplier_paid_u_ = next_sup;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::release_cash_call(const std::string& account_id, Money reserved_u, const std::string& reason,
                                      const std::string& res_id, std::string& err) {
    if (reserved_u == 0) return true;
    if (reserved_u < 0) {
        err = "BAD_AMOUNT";
        return false;
    }
    Account& acc = get_account(account_id);
    if (acc.cash_call_u < reserved_u) {
        err = "INVARIANT_CALL_CASH";
        return false;
    }
    Money next_call = 0, next_free = 0;
    if (!safe_sub(acc.cash_call_u, reserved_u, next_call) || !safe_add(acc.cash_free_u, reserved_u, next_free)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, "CASH", "call", -reserved_u, acc.cash_call_u, next_call, reason, res_id);
    push_entry(pid, account_id, "CASH", "free", reserved_u, acc.cash_free_u, next_free, reason, res_id);
    acc.cash_call_u = next_call;
    acc.cash_free_u = next_free;
    touched_accounts_.insert(account_id);
    return true;
}

bool LedgerOverlay::expire_free_ic(const std::string& account_id, const std::string& instrument_id,
                                   const std::string& ref_id, Credits& expired_out, std::string& err) {
    Position& pos = get_position(account_id, instrument_id);
    expired_out = pos.free_ic;
    if (expired_out <= 0) {
        expired_out = 0;
        return true;
    }
    Credits next_exp = 0;
    if (!safe_add(pos.expired_ic, expired_out, next_exp)) {
        err = "NUMERIC_OVERFLOW";
        return false;
    }
    std::string pid = alloc_posting_id();
    push_entry(pid, account_id, instrument_id, "free", -expired_out, pos.free_ic, 0, "INSTRUMENT_EXPIRED", ref_id);
    push_entry(pid, account_id, instrument_id, "expired", expired_out, pos.expired_ic, next_exp, "INSTRUMENT_EXPIRED", ref_id);
    pos.free_ic = 0;
    pos.expired_ic = next_exp;
    touched_positions_.insert({account_id, instrument_id});
    return true;
}

void LedgerOverlay::commit() {
    for (auto& [k, v] : accounts_ov_) {
        base_.accounts[k] = std::move(v);
    }
    for (auto& [k, v] : positions_ov_) {
        base_.positions[k] = std::move(v);
    }
    base_.initial_cash_u = initial_cash_u_;
    base_.supplier_paid_u = supplier_paid_u_;
    for (const auto& [inst, delta] : issued_ic_delta_) {
        base_.issued_ic[inst] += delta;
    }
    base_.next_posting_id = next_posting_id_;
}

}  // namespace tokenx
