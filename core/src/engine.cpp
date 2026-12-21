#include "tokenx/engine.hpp"

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <sstream>
#include <tuple>

namespace tokenx {

// Declared in task.cpp
std::string serialize_instrument_json(const Instrument& inst);
std::string serialize_task_json(const Task& t);
std::string serialize_reservation_json(const Reservation& r);

namespace {

std::string serialize_order_json(const Order& o) {
    JsonObj j;
    j.add_str("order_id", o.order_id);
    j.add_str("client_order_id", o.client_order_id);
    j.add_str("account_id", o.account_id);
    j.add_str("instrument_id", o.instrument_id);
    j.add_str("side", to_string(o.side));
    j.add_str("type", to_string(o.type));
    j.add_str("tif", to_string(o.tif));
    j.add_bool("post_only", o.post_only);
    j.add_int("price_ticks", o.price_ticks);
    j.add_int("qty_lots", o.qty_lots);
    j.add_int("filled_lots", o.filled_lots);
    j.add_int("cancelled_lots", o.cancelled_lots);
    j.add_int("leaves_lots", o.leaves_lots);
    j.add_int("accepted_seq", o.accepted_seq);
    j.add_int("accepted_ts_ms", o.accepted_ts_ms);
    j.add_str("status", to_string(o.status));
    j.add_str("last_reason", o.last_reason);
    j.add_opt_str("task_id", o.task_id);
    j.add_opt_str("decision_id", o.decision_id);
    j.add_opt_int("plan_version", o.plan_version);
    j.add_opt_str("auction_id", o.auction_id);
    return j.finish();
}

std::string serialize_order_update_json(const Order& o, const std::string& reason) {
    JsonObj j;
    j.add_str("order_id", o.order_id);
    j.add_str("client_order_id", o.client_order_id);
    j.add_str("account_id", o.account_id);
    j.add_str("instrument_id", o.instrument_id);
    j.add_str("side", to_string(o.side));
    j.add_int("price_ticks", o.price_ticks);
    j.add_int("qty_lots", o.qty_lots);
    j.add_str("status", to_string(o.status));
    j.add_int("filled_lots", o.filled_lots);
    j.add_int("cancelled_lots", o.cancelled_lots);
    j.add_int("leaves_lots", o.leaves_lots);
    j.add_opt_str("task_id", o.task_id);
    j.add_opt_str("decision_id", o.decision_id);
    j.add_str("reason", reason);
    return j.finish();
}

std::string serialize_trade_json(const Trade& t) {
    JsonObj j;
    j.add_str("trade_id", t.trade_id);
    j.add_str("instrument_id", t.instrument_id);
    j.add_str("buy_order_id", t.buy_order_id);
    j.add_str("sell_order_id", t.sell_order_id);
    j.add_str("buyer_account_id", t.buyer_account_id);
    j.add_str("seller_account_id", t.seller_account_id);
    j.add_int("px_ticks", t.px_ticks);
    j.add_int("qty_lots", t.qty_lots);
    j.add_int("turnover_u", t.turnover_u);
    j.add_str("aggressor", t.aggressor);
    j.add_opt_str("auction_id", t.auction_id);
    return j.finish();
}

// Minimal recursive descent JSON parser for Engine::restore_json
struct JVal {
    enum Type { NUL, BOOL, INT, STR, ARR, OBJ } type = NUL;
    bool b = false;
    std::int64_t i = 0;
    std::string s;
    std::vector<JVal> arr;
    std::map<std::string, JVal> obj;

    const JVal* get(const std::string& k) const {
        if (type != OBJ) return nullptr;
        auto it = obj.find(k);
        return it == obj.end() ? nullptr : &it->second;
    }
    std::string str(const std::string& k, const std::string& def = "") const {
        auto v = get(k);
        return (v && v->type == STR) ? v->s : def;
    }
    std::optional<std::string> opt_str(const std::string& k) const {
        auto v = get(k);
        if (!v || v->type == NUL) return std::nullopt;
        if (v->type == STR) return v->s;
        return std::nullopt;
    }
    std::int64_t num(const std::string& k, std::int64_t def = 0) const {
        auto v = get(k);
        return (v && v->type == INT) ? v->i : def;
    }
    std::optional<std::int64_t> opt_num(const std::string& k) const {
        auto v = get(k);
        if (!v || v->type == NUL) return std::nullopt;
        if (v->type == INT) return v->i;
        return std::nullopt;
    }
    bool boolean(const std::string& k, bool def = false) const {
        auto v = get(k);
        return (v && v->type == BOOL) ? v->b : def;
    }
};

class JParser {
public:
    explicit JParser(std::string_view src) : src_(src), pos_(0) {}

    bool parse(JVal& out) {
        skip_ws();
        if (!parse_val(out)) return false;
        skip_ws();
        return pos_ == src_.size();
    }

private:
    std::string_view src_;
    std::size_t pos_;

    void skip_ws() {
        while (pos_ < src_.size() && std::isspace(static_cast<unsigned char>(src_[pos_]))) pos_++;
    }

    bool parse_val(JVal& out) {
        skip_ws();
        if (pos_ >= src_.size()) return false;
        char c = src_[pos_];
        if (c == '{') return parse_obj(out);
        if (c == '[') return parse_arr(out);
        if (c == '"') {
            out.type = JVal::STR;
            return parse_str(out.s);
        }
        if (c == 't' && src_.substr(pos_, 4) == "true") {
            pos_ += 4;
            out.type = JVal::BOOL;
            out.b = true;
            return true;
        }
        if (c == 'f' && src_.substr(pos_, 5) == "false") {
            pos_ += 5;
            out.type = JVal::BOOL;
            out.b = false;
            return true;
        }
        if (c == 'n' && src_.substr(pos_, 4) == "null") {
            pos_ += 4;
            out.type = JVal::NUL;
            return true;
        }
        if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) {
            std::size_t start = pos_;
            if (src_[pos_] == '-') pos_++;
            while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) pos_++;
            std::string num_s(src_.substr(start, pos_ - start));
            out.type = JVal::INT;
            out.i = std::strtoll(num_s.c_str(), nullptr, 10);
            return true;
        }
        return false;
    }

    bool parse_str(std::string& out) {
        if (pos_ >= src_.size() || src_[pos_] != '"') return false;
        pos_++;
        out.clear();
        while (pos_ < src_.size()) {
            char c = src_[pos_++];
            if (c == '"') return true;
            if (c == '\\') {
                if (pos_ >= src_.size()) return false;
                char e = src_[pos_++];
                switch (e) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        if (pos_ + 4 > src_.size()) return false;
                        unsigned int code = std::strtoul(std::string(src_.substr(pos_, 4)).c_str(), nullptr, 16);
                        pos_ += 4;
                        if (code < 0x80) out.push_back(static_cast<char>(code));
                        else out.push_back('?');
                        break;
                    }
                    default: return false;
                }
            } else {
                out.push_back(c);
            }
        }
        return false;
    }

    bool parse_arr(JVal& out) {
        pos_++;  // '['
        out.type = JVal::ARR;
        skip_ws();
        if (pos_ < src_.size() && src_[pos_] == ']') {
            pos_++;
            return true;
        }
        while (pos_ < src_.size()) {
            JVal elem;
            if (!parse_val(elem)) return false;
            out.arr.push_back(std::move(elem));
            skip_ws();
            if (pos_ >= src_.size()) return false;
            if (src_[pos_] == ']') {
                pos_++;
                return true;
            }
            if (src_[pos_] != ',') return false;
            pos_++;
        }
        return false;
    }

    bool parse_obj(JVal& out) {
        pos_++;  // '{'
        out.type = JVal::OBJ;
        skip_ws();
        if (pos_ < src_.size() && src_[pos_] == '}') {
            pos_++;
            return true;
        }
        while (pos_ < src_.size()) {
            skip_ws();
            std::string key;
            if (!parse_str(key)) return false;
            skip_ws();
            if (pos_ >= src_.size() || src_[pos_] != ':') return false;
            pos_++;
            JVal val;
            if (!parse_val(val)) return false;
            out.obj.emplace(std::move(key), std::move(val));
            skip_ws();
            if (pos_ >= src_.size()) return false;
            if (src_[pos_] == '}') {
                pos_++;
                return true;
            }
            if (src_[pos_] != ',') return false;
            pos_++;
        }
        return false;
    }
};

}  // namespace

Event Engine::make_event(const CommandEnvelope& env, const std::string& kind, const std::string& payload_json) {
    last_seq_ += 1;
    return Event{1, last_seq_, env.cmd_seq, env.ts_ms, kind, payload_json};
}

ApplyResult Engine::reject(const CommandEnvelope& env, const std::string& code, const std::string& message,
                           const std::string& details_json) {
    ApplyResult res;
    res.accepted = false;
    res.code = code;
    res.message = message;
    res.details_json = details_json;

    JsonObj p;
    p.add_str("command_id", env.command_id);
    p.add_str("actor_id", env.actor_id);
    p.add_str("code", code);
    p.add_str("message", message);
    p.add_raw("details", details_json);
    res.events.push_back(make_event(env, "CommandRejected", p.finish()));
    return res;
}

void Engine::append_ledger_and_balance_events(const CommandEnvelope& env, const LedgerOverlay& ov,
                                              std::vector<Event>& events) {
    for (const auto& e : ov.entries()) {
        JsonObj j;
        j.add_str("posting_id", e.posting_id);
        j.add_str("owner", e.owner);
        j.add_str("asset", e.asset);
        j.add_str("bucket", e.bucket);
        j.add_int("delta", e.delta);
        j.add_int("before", e.before);
        j.add_int("after", e.after);
        j.add_str("reason", e.reason);
        j.add_str("ref_id", e.ref_id);
        events.push_back(make_event(env, "LedgerPosted", j.finish()));
    }

    // Collect all touched accounts (cash or position) in sorted order
    std::set<std::string> all_accts = ov.touched_accounts();
    std::map<std::string, std::set<std::string>> touched_insts_by_acct;
    for (const auto& [aid, iid] : ov.touched_positions()) {
        all_accts.insert(aid);
        touched_insts_by_acct[aid].insert(iid);
    }

    for (const auto& aid : all_accts) {
        const Account* acc = ledger_.find_account(aid);
        if (!acc) continue;
        JsonObj b;
        b.add_str("account_id", acc->account_id);
        b.add_int("cash_free_u", acc->cash_free_u);
        b.add_int("cash_order_u", acc->cash_order_u);
        b.add_int("cash_call_u", acc->cash_call_u);
        b.add_int("cash_total_u", acc->cash_total_u());
        std::string pos_arr = "[";
        bool first_p = true;
        auto it = touched_insts_by_acct.find(aid);
        if (it != touched_insts_by_acct.end()) {
            for (const auto& iid : it->second) {
                const Position* p = ledger_.find_position(aid, iid);
                if (!p) continue;
                if (!first_p) pos_arr.push_back(',');
                first_p = false;
                JsonObj pj;
                pj.add_str("instrument_id", p->instrument_id);
                pj.add_int("free_ic", p->free_ic);
                pj.add_int("order_ic", p->order_ic);
                pj.add_int("call_ic", p->call_ic);
                pj.add_int("used_ic", p->used_ic);
                pj.add_int("expired_ic", p->expired_ic);
                pos_arr.append(pj.finish());
            }
        }
        pos_arr.push_back(']');
        b.add_raw("positions", pos_arr);
        events.push_back(make_event(env, "BalanceChanged", b.finish()));
    }
}

void Engine::append_book_delta_events(const CommandEnvelope& env,
                                      const std::map<std::tuple<std::string, Side, Tick>, Lots>& changed_levels,
                                      std::vector<Event>& events) {
    for (const auto& [key, rem] : changed_levels) {
        JsonObj j;
        j.add_str("instrument_id", std::get<0>(key));
        j.add_str("side", to_string(std::get<1>(key)));
        j.add_int("price_ticks", std::get<2>(key));
        j.add_int("remaining_lots", rem);
        events.push_back(make_event(env, "BookDelta", j.finish()));
    }
}

void Engine::verify_post_commit(ApplyResult& res) {
    // §6.1: Fast O(instruments) check on every commit; full scan on small books or periodically every 512 commands.
    for (const auto& [iid, book] : books_) {
        const auto phase = instruments_.at(iid).phase;
        if (phase == MarketPhase::CLOB && !book.bids.empty() && !book.asks.empty()) {
            if (book.bids.begin()->first >= book.asks.begin()->first) {
                halted_fatal_ = true;
                res.accepted = false;
                res.fatal_invariant_failure = true;
                res.code = "INVARIANT_FAILURE";
                res.message = "Crossed CLOB book on " + iid;
                return;
            }
        } else if (phase == MarketPhase::EXPIRED && !book.active_index.empty()) {
            halted_fatal_ = true;
            res.accepted = false;
            res.fatal_invariant_failure = true;
            res.code = "INVARIANT_FAILURE";
            res.message = "Active orders remain on expired " + iid;
            return;
        }
    }
    if (orders_.size() <= 500 || (last_cmd_seq_ % 512 == 0)) {
        auto inv_err = check_all_invariants();
        if (inv_err.has_value()) {
            halted_fatal_ = true;
            res.accepted = false;
            res.fatal_invariant_failure = true;
            res.code = "INVARIANT_FAILURE";
            res.message = *inv_err;
        }
    }
}

std::int64_t Engine::count_active_reservations(const std::string& account_id) const {
    std::int64_t cnt = 0;
    for (const auto& [_, r] : reservations_) {
        if (r.account_id == account_id &&
            (r.state == ReservationState::RESERVED || r.state == ReservationState::DISPATCHED ||
             r.state == ReservationState::PENDING_RECONCILIATION)) {
            cnt++;
        }
    }
    return cnt;
}

bool Engine::has_pending_item_reservation(const std::string& task_id, const std::string& item_id) const {
    for (const auto& [_, r] : reservations_) {
        if (r.task_id == task_id && r.item_id == item_id &&
            (r.state == ReservationState::RESERVED || r.state == ReservationState::DISPATCHED ||
             r.state == ReservationState::PENDING_RECONCILIATION)) {
            return true;
        }
    }
    return false;
}

ApplyResult Engine::apply(const CommandEnvelope& env) {
    if (halted_fatal_) {
        return reject(env, "ENGINE_HALTED", "Engine halted due to previous invariant failure.");
    }
    if (env.cmd_seq <= last_cmd_seq_) {
        return reject(env, "BAD_CMD_SEQ", "cmd_seq must be strictly monotonic.");
    }
    if (!initialized_ && !std::holds_alternative<InitRunCmd>(env.payload)) {
        last_cmd_seq_ = env.cmd_seq;
        return reject(env, "NOT_INITIALIZED", "Run is not initialized.");
    }
    if (initialized_ && !env.run_id.empty() && env.run_id != run_id_) {
        last_cmd_seq_ = env.cmd_seq;
        return reject(env, "WRONG_RUN", "Command run_id does not match active run.");
    }
    last_cmd_seq_ = env.cmd_seq;

    return std::visit(
        [&](const auto& cmd) -> ApplyResult {
            using T = std::decay_t<decltype(cmd)>;
            if constexpr (std::is_same_v<T, InitRunCmd>) return handle_init_run(env, cmd);
            else if constexpr (std::is_same_v<T, IssueQuotaCmd>) return handle_issue_quota(env, cmd);
            else if constexpr (std::is_same_v<T, SetAccountStatusCmd>) return handle_set_account_status(env, cmd);
            else if constexpr (std::is_same_v<T, OpenAuctionCmd>) return handle_open_auction(env, cmd);
            else if constexpr (std::is_same_v<T, ClearAuctionCmd>) return handle_clear_auction(env, cmd);
            else if constexpr (std::is_same_v<T, ExpireInstrumentCmd>) return handle_expire_instrument(env, cmd);
            else if constexpr (std::is_same_v<T, PlaceOrderCmd>) return handle_place_order(env, cmd);
            else if constexpr (std::is_same_v<T, CancelOrderCmd>) return handle_cancel_order(env, cmd);
            else if constexpr (std::is_same_v<T, ReplaceOrderCmd>) return handle_replace_order(env, cmd);
            else if constexpr (std::is_same_v<T, CreateTaskCmd>) return handle_create_task(env, cmd);
            else if constexpr (std::is_same_v<T, StopTaskCmd>) return handle_stop_task(env, cmd);
            else if constexpr (std::is_same_v<T, SetPlanCmd>) return handle_set_plan(env, cmd);
            else if constexpr (std::is_same_v<T, ReserveCallCmd>) return handle_reserve_call(env, cmd);
            else if constexpr (std::is_same_v<T, MarkDispatchedCmd>) return handle_mark_dispatched(env, cmd);
            else if constexpr (std::is_same_v<T, SettleCallCmd>) return handle_settle_call(env, cmd);
            else if constexpr (std::is_same_v<T, FailCallCmd>) return handle_fail_call(env, cmd);
            else if constexpr (std::is_same_v<T, ReconcileCallCmd>) return handle_reconcile_call(env, cmd);
            else if constexpr (std::is_same_v<T, ApplyQuoteCmd>) return handle_apply_quote(env, cmd);
            else if constexpr (std::is_same_v<T, ApplyShockCmd>) return handle_apply_shock(env, cmd);
            else if constexpr (std::is_same_v<T, EndShockCmd>) return handle_end_shock(env, cmd);
            else if constexpr (std::is_same_v<T, RecordDecisionCmd>) return handle_record_decision(env, cmd);
            else if constexpr (std::is_same_v<T, SetStrategyCmd>) return handle_set_strategy(env, cmd);
        },
        env.payload);
}

ApplyResult Engine::handle_init_run(const CommandEnvelope& env, const InitRunCmd& cmd) {
    if (initialized_) return reject(env, "ALREADY_INITIALIZED", "Run already initialized.");
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "InitRun requires internal role.");
    if (cmd.fee_bps != 0) return reject(env, "UNSUPPORTED_FEE", "fee_bps must be 0 in P0.");
    if (cmd.lot_ic <= 0 || cmd.tick_size_u <= 0) return reject(env, "BAD_CONFIG", "lot_ic and tick_size_u must be > 0.");
    if (cmd.instruments.empty()) return reject(env, "BAD_CONFIG", "At least one instrument required.");

    run_id_ = env.run_id;
    market_mode_ = cmd.market_mode;
    lot_ic_ = cmd.lot_ic;
    tick_size_u_ = cmd.tick_size_u;
    fee_bps_ = cmd.fee_bps;
    risk_ = cmd.risk;

    MarketPhase init_phase = (market_mode_ == MarketMode::FBA_ONLY) ? MarketPhase::FBA : MarketPhase::CLOB;
    for (const auto& def : cmd.instruments) {
        if (def.id.empty() || instruments_.count(def.id)) {
            instruments_.clear();
            books_.clear();
            return reject(env, "DUPLICATE_INSTRUMENT", "Duplicate or empty instrument_id: " + def.id);
        }
        Instrument inst;
        inst.id = def.id;
        inst.model = def.model;
        inst.meter_version = def.meter_version;
        inst.service_tier = def.service_tier;
        inst.start_ms = def.start_ms;
        inst.expiry_ms = def.expiry_ms;
        inst.lot_ic = def.lot_ic > 0 ? def.lot_ic : lot_ic_;
        inst.tick_size_u = def.tick_size_u > 0 ? def.tick_size_u : tick_size_u_;
        inst.status = InstrumentStatus::ACTIVE;
        inst.phase = init_phase;
        inst.ref_ticks = def.ref_ticks;
        inst.quality_code_bps = def.quality_code_bps;
        instruments_.emplace(inst.id, std::move(inst));
        books_.emplace(def.id, OrderBook{});
        ledger_.issued_ic[def.id] = 0;
    }
    initialized_ = true;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj p;
    p.add_str("run_id", run_id_);
    p.add_str("market_mode", to_string(market_mode_));
    p.add_int("lot_ic", lot_ic_);
    p.add_int("tick_size_u", tick_size_u_);
    p.add_int("fee_bps", fee_bps_);
    res.events.push_back(make_event(env, "RunInitialized", p.finish()));
    res.result_json = "{\"run_id\":" + json_str(run_id_) + "}";
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_issue_quota(const CommandEnvelope& env, const IssueQuotaCmd& cmd) {
    if (env.actor_role != "internal") {
        return reject(env, "FORBIDDEN", "Only internal initializer may issue cash or quota.");
    }
    if (cmd.account_id.empty()) return reject(env, "BAD_ACCOUNT", "account_id required.");
    if (cmd.cash_u < 0 || cmd.qty_ic < 0) return reject(env, "BAD_AMOUNT", "Negative issuance rejected.");
    if (!cmd.instrument_id.empty()) {
        auto it = instruments_.find(cmd.instrument_id);
        if (it == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument: " + cmd.instrument_id);
        if (it->second.status == InstrumentStatus::EXPIRED) return reject(env, "EXPIRED", "Instrument expired.");
    } else if (cmd.qty_ic > 0) {
        return reject(env, "UNKNOWN_INSTRUMENT", "instrument_id required when qty_ic > 0.");
    }

    LedgerOverlay ov(ledger_);
    std::string err;
    if (!ov.issue_cash(cmd.account_id, cmd.role, cmd.cash_u, cmd.subscription_cost_u, env.command_id, err)) {
        return reject(env, err, "Cash issuance failed.");
    }
    if (!cmd.instrument_id.empty()) {
        if (!ov.issue_ic(cmd.account_id, cmd.instrument_id, cmd.qty_ic, env.command_id, err)) {
            return reject(env, err, "IC issuance failed.");
        }
    }
    ov.commit();

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    if (cmd.cash_u > 0 || cmd.qty_ic == 0) {
        JsonObj af;
        af.add_str("account_id", cmd.account_id);
        af.add_str("role", cmd.role);
        af.add_int("cash_u", cmd.cash_u);
        af.add_int("subscription_cost_u", cmd.subscription_cost_u);
        res.events.push_back(make_event(env, "AccountFunded", af.finish()));
    }
    if (cmd.qty_ic > 0) {
        JsonObj qi;
        qi.add_str("account_id", cmd.account_id);
        qi.add_str("instrument_id", cmd.instrument_id);
        qi.add_int("qty_ic", cmd.qty_ic);
        res.events.push_back(make_event(env, "QuotaIssued", qi.finish()));
    }
    append_ledger_and_balance_events(env, ov, res.events);
    res.result_json = account_balances_json(cmd.account_id);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_set_account_status(const CommandEnvelope& env, const SetAccountStatusCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        return reject(env, "FORBIDDEN", "Operator or internal role required.");
    }
    auto it = ledger_.accounts.find(cmd.account_id);
    if (it == ledger_.accounts.end()) return reject(env, "UNKNOWN_ACCOUNT", "Account not found.");
    it->second.active = cmd.active;
    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj p;
    p.add_str("account_id", cmd.account_id);
    p.add_bool("active", cmd.active);
    std::string p_str = p.finish();
    res.events.push_back(make_event(env, "AccountStatusChanged", p_str));
    res.result_json = std::move(p_str);
    return res;
}

ApplyResult Engine::handle_open_auction(const CommandEnvelope& env, const OpenAuctionCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "Calendar command requires internal role.");
    auto it = instruments_.find(cmd.instrument_id);
    if (it == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument.");
    Instrument& inst = it->second;
    if (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms) {
        return reject(env, "EXPIRED", "Cannot open auction on expired instrument.");
    }

    OrderBook& book = books_.at(cmd.instrument_id);
    LedgerOverlay ov(ledger_);
    std::string err;

    // Cancel all resting CLOB orders in deterministic accepted_seq order (reason PHASE_CHANGE)
    auto active_ids = book.active_order_ids_sorted_by_seq(orders_);
    std::vector<Order> cancelled_orders;
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;

    // Compute anchor BEFORE clearing book (in case we fall back to mid)
    Tick anchor = 100;
    if (cmd.anchor_override_ticks.has_value()) {
        anchor = *cmd.anchor_override_ticks;
    } else if (inst.last_trade_ticks.has_value()) {
        anchor = *inst.last_trade_ticks;
    } else if (inst.ref_ticks.has_value()) {
        anchor = *inst.ref_ticks;
    } else if (book.best_bid().has_value() && book.best_ask().has_value()) {
        anchor = (*book.best_bid() + *book.best_ask()) / 2;
    }

    for (const auto& oid : active_ids) {
        Order& o = orders_.at(oid);
        Lots rem = o.leaves_lots;
        if (rem <= 0) continue;
        if (o.side == Side::BUY) {
            Money hold_u = 0;
            if (!notional_u(o.price_ticks, rem, inst.tick_size_u, hold_u) ||
                !ov.release_cash_order(o.account_id, hold_u, "PHASE_CHANGE", o.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing cash hold.");
            }
            if (o.task_id.has_value()) {
                auto tit = tasks_.find(*o.task_id);
                if (tit != tasks_.end()) tit->second.committed_u -= hold_u;
            }
        } else {
            Credits hold_ic = 0;
            if (!safe_mul(rem, inst.lot_ic, hold_ic) ||
                !ov.release_ic_order(o.account_id, inst.id, hold_ic, "PHASE_CHANGE", o.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing IC hold.");
            }
        }
        book.remove_order(o);
        deltas[{inst.id, o.side, o.price_ticks}] = book.level_qty(o.side, o.price_ticks);
        o.cancelled_lots += rem;
        o.leaves_lots = 0;
        o.status = OrderStatus::CANCELLED;
        o.last_reason = "PHASE_CHANGE";
        cancelled_orders.push_back(o);
    }

    ov.commit();
    inst.phase = MarketPhase::FBA;
    inst.active_auction_id = cmd.auction_id;
    inst.auction_anchor_ticks = anchor;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    for (const auto& o : cancelled_orders) {
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, "PHASE_CHANGE")));
    }
    JsonObj ph;
    ph.add_str("instrument_id", inst.id);
    ph.add_str("phase", "FBA");
    ph.add_str("auction_id", cmd.auction_id);
    ph.add_int("anchor_ticks", anchor);
    ph.add_int("effective_ms", env.ts_ms);
    res.events.push_back(make_event(env, "PhaseChanged", ph.finish()));
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);

    JsonObj rj;
    rj.add_str("instrument_id", inst.id);
    rj.add_str("phase", "FBA");
    rj.add_str("auction_id", cmd.auction_id);
    rj.add_int("anchor_ticks", anchor);
    rj.add_int("cancelled_count", static_cast<std::int64_t>(cancelled_orders.size()));
    res.result_json = rj.finish();
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_clear_auction(const CommandEnvelope& env, const ClearAuctionCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "Calendar command requires internal role.");
    auto it = instruments_.find(cmd.instrument_id);
    if (it == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument.");
    Instrument& inst = it->second;
    if (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms) {
        return reject(env, "EXPIRED", "Instrument expired; expiry takes precedence over clearing.");
    }
    if (inst.phase != MarketPhase::FBA) {
        return reject(env, "WRONG_PHASE", "Instrument is not in FBA phase.");
    }

    OrderBook& book = books_.at(cmd.instrument_id);
    Tick anchor = 100;
    if (inst.auction_anchor_ticks.has_value()) {
        anchor = *inst.auction_anchor_ticks;
    } else if (inst.last_trade_ticks.has_value()) {
        anchor = *inst.last_trade_ticks;
    } else if (inst.ref_ticks.has_value()) {
        anchor = *inst.ref_ticks;
    } else if (book.best_bid().has_value() && book.best_ask().has_value()) {
        anchor = (*book.best_bid() + *book.best_ask()) / 2;
    }

    std::string auction_id = !cmd.auction_id.empty()
                                 ? cmd.auction_id
                                 : inst.active_auction_id.value_or("fba-" + std::to_string(env.ts_ms));

    FbaPlan plan = compute_fba_plan(book, orders_, anchor);
    LedgerOverlay ov(ledger_);
    std::string err;

    // Track staged task budget deltas
    std::map<std::string, std::pair<Money, Money>> task_deltas;  // task_id -> (spent_delta, committed_delta)

    std::vector<Trade> trades;
    std::map<std::string, Lots> filled_by_oid;
    std::map<std::string, Lots> cancelled_by_oid;

    for (const auto& a : plan.buy_allocs) {
        filled_by_oid[a.order_id] = a.fill_lots;
        cancelled_by_oid[a.order_id] = a.cancel_lots;
    }
    for (const auto& a : plan.sell_allocs) {
        filled_by_oid[a.order_id] = a.fill_lots;
        cancelled_by_oid[a.order_id] = a.cancel_lots;
    }

    if (plan.clearing_px.has_value() && plan.clearing_qty > 0) {
        Tick px = *plan.clearing_px;
        // Greedy deterministic pairing of buy_allocs and sell_allocs
        std::size_t bi = 0, si = 0;
        Lots b_rem = (bi < plan.buy_allocs.size()) ? plan.buy_allocs[bi].fill_lots : 0;
        Lots s_rem = (si < plan.sell_allocs.size()) ? plan.sell_allocs[si].fill_lots : 0;

        while (bi < plan.buy_allocs.size() && si < plan.sell_allocs.size()) {
            while (bi < plan.buy_allocs.size() && b_rem == 0) {
                bi++;
                if (bi < plan.buy_allocs.size()) b_rem = plan.buy_allocs[bi].fill_lots;
            }
            while (si < plan.sell_allocs.size() && s_rem == 0) {
                si++;
                if (si < plan.sell_allocs.size()) s_rem = plan.sell_allocs[si].fill_lots;
            }
            if (bi >= plan.buy_allocs.size() || si >= plan.sell_allocs.size()) break;

            Lots fill = std::min(b_rem, s_rem);
            const Order& bo = orders_.at(plan.buy_allocs[bi].order_id);
            const Order& so = orders_.at(plan.sell_allocs[si].order_id);

            Money held_u = 0, fill_u = 0;
            Credits qty_ic = 0;
            if (!notional_u(bo.price_ticks, fill, inst.tick_size_u, held_u) ||
                !notional_u(px, fill, inst.tick_size_u, fill_u) ||
                !safe_mul(fill, inst.lot_ic, qty_ic)) {
                return reject(env, "NUMERIC_OVERFLOW", "FBA trade overflow.");
            }
            std::string tid = format_id("t-", next_trade_num_ + static_cast<std::int64_t>(trades.size()));
            if (!ov.settle_trade(bo.account_id, so.account_id, inst.id, held_u, fill_u, qty_ic, tid, err)) {
                return reject(env, err, "FBA settlement failed.");
            }
            if (bo.task_id.has_value()) {
                task_deltas[*bo.task_id].first += fill_u;
                task_deltas[*bo.task_id].second -= held_u;
            }
            Trade tr;
            tr.trade_id = tid;
            tr.instrument_id = inst.id;
            tr.buy_order_id = bo.order_id;
            tr.sell_order_id = so.order_id;
            tr.buyer_account_id = bo.account_id;
            tr.seller_account_id = so.account_id;
            tr.px_ticks = px;
            tr.qty_lots = fill;
            tr.turnover_u = fill_u;
            tr.aggressor = "AUCTION";
            tr.auction_id = auction_id;
            tr.ts_ms = env.ts_ms;
            trades.push_back(std::move(tr));

            b_rem -= fill;
            s_rem -= fill;
        }
    }

    // Release holds for all unallocated remainder lots in deterministic order_id order
    std::vector<std::string> all_oids;
    all_oids.reserve(plan.buy_allocs.size() + plan.sell_allocs.size());
    for (const auto& a : plan.buy_allocs) all_oids.push_back(a.order_id);
    for (const auto& a : plan.sell_allocs) all_oids.push_back(a.order_id);
    std::sort(all_oids.begin(), all_oids.end());

    for (const auto& oid : all_oids) {
        const Order& o = orders_.at(oid);
        Lots cancel_lots = cancelled_by_oid[oid];
        if (cancel_lots > 0) {
            if (o.side == Side::BUY) {
                Money rel_u = 0;
                if (!notional_u(o.price_ticks, cancel_lots, inst.tick_size_u, rel_u) ||
                    !ov.release_cash_order(o.account_id, rel_u, "AUCTION_UNFILLED", o.order_id, err)) {
                    return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "FBA buy remainder release failed.");
                }
                if (o.task_id.has_value()) {
                    task_deltas[*o.task_id].second -= rel_u;
                }
            } else {
                Credits rel_ic = 0;
                if (!safe_mul(cancel_lots, inst.lot_ic, rel_ic) ||
                    !ov.release_ic_order(o.account_id, inst.id, rel_ic, "AUCTION_UNFILLED", o.order_id, err)) {
                    return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "FBA sell remainder release failed.");
                }
            }
        }
    }

    // Commit everything atomically
    ov.commit();
    next_trade_num_ += static_cast<std::int64_t>(trades.size());
    for (const auto& [tid, delta] : task_deltas) {
        auto tit = tasks_.find(tid);
        if (tit != tasks_.end()) {
            tit->second.spent_u += delta.first;
            tit->second.committed_u += delta.second;
        }
    }

    // Record book deltas (all levels go to 0)
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;
    for (const auto& [px, _] : book.bids) deltas[{inst.id, Side::BUY, px}] = 0;
    for (const auto& [px, _] : book.asks) deltas[{inst.id, Side::SELL, px}] = 0;
    book.clear_all();

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";

    for (auto& tr : trades) {
        auto ev = make_event(env, "TradeExecuted", serialize_trade_json(tr));
        tr.seq = ev.seq;
        res.events.push_back(std::move(ev));
    }

    for (const auto& oid : all_oids) {
        Order& o = orders_.at(oid);
        Lots f = filled_by_oid[oid];
        Lots c = cancelled_by_oid[oid];
        o.filled_lots += f;
        o.cancelled_lots += c;
        o.leaves_lots = 0;
        if (c > 0) {
            o.status = OrderStatus::CANCELLED;
            o.last_reason = "AUCTION_UNFILLED";
            res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, "AUCTION_UNFILLED")));
        } else {
            o.status = OrderStatus::FILLED;
            o.last_reason = "AUCTION_FILLED";
            res.events.push_back(make_event(env, "OrderUpdated", serialize_order_update_json(o, "AUCTION_FILLED")));
        }
    }

    if (plan.clearing_px.has_value() && plan.clearing_qty > 0) {
        inst.last_trade_ticks = *plan.clearing_px;
    }

    JsonObj ac;
    ac.add_str("auction_id", auction_id);
    ac.add_str("instrument_id", inst.id);
    ac.add_opt_int("px_ticks", plan.clearing_px);
    ac.add_int("qty_lots", plan.clearing_qty);
    ac.add_int("imbalance_lots", plan.imbalance_lots);
    ac.add_int("anchor_ticks", anchor);
    ac.add_int("trade_count", static_cast<std::int64_t>(trades.size()));
    res.events.push_back(make_event(env, "AuctionCleared", ac.finish()));

    inst.phase = cmd.next_phase;
    if (cmd.next_phase == MarketPhase::FBA) {
        inst.active_auction_id = "fba-" + std::to_string(env.ts_ms);
        inst.auction_anchor_ticks = inst.last_trade_ticks.has_value() ? inst.last_trade_ticks : inst.ref_ticks;
    } else {
        inst.active_auction_id = std::nullopt;
        inst.auction_anchor_ticks = std::nullopt;
    }

    JsonObj ph;
    ph.add_str("instrument_id", inst.id);
    ph.add_str("phase", to_string(inst.phase));
    ph.add_int("effective_ms", env.ts_ms);
    res.events.push_back(make_event(env, "PhaseChanged", ph.finish()));

    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);

    JsonObj rj;
    rj.add_str("auction_id", auction_id);
    rj.add_str("instrument_id", inst.id);
    rj.add_opt_int("px_ticks", plan.clearing_px);
    rj.add_int("qty_lots", plan.clearing_qty);
    rj.add_int("imbalance_lots", plan.imbalance_lots);
    rj.add_int("trade_count", static_cast<std::int64_t>(trades.size()));
    res.result_json = rj.finish();
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_expire_instrument(const CommandEnvelope& env, const ExpireInstrumentCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "Expiry requires internal role.");
    auto it = instruments_.find(cmd.instrument_id);
    if (it == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument.");
    Instrument& inst = it->second;
    if (inst.status == InstrumentStatus::EXPIRED) {
        ApplyResult res;
        res.accepted = true;
        res.code = "ALREADY_EXPIRED";
        res.result_json = "{\"instrument_id\":" + json_str(inst.id) + ",\"already_expired\":true}";
        return res;
    }

    OrderBook& book = books_.at(cmd.instrument_id);
    LedgerOverlay ov(ledger_);
    std::string err;

    // 1. Cancel all resting orders sorted by order_id (stable order per §6.4)
    std::vector<std::string> oids;
    oids.reserve(book.active_index.size());
    for (const auto& [oid, _] : book.active_index) oids.push_back(oid);
    std::sort(oids.begin(), oids.end());

    std::vector<Order> cancelled_orders;
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;
    for (const auto& oid : oids) {
        Order& o = orders_.at(oid);
        Lots rem = o.leaves_lots;
        if (o.side == Side::BUY) {
            Money hold_u = 0;
            if (!notional_u(o.price_ticks, rem, inst.tick_size_u, hold_u) ||
                !ov.release_cash_order(o.account_id, hold_u, "EXPIRED", o.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Expiry cash release failed.");
            }
            if (o.task_id.has_value()) {
                auto tit = tasks_.find(*o.task_id);
                if (tit != tasks_.end()) tit->second.committed_u -= hold_u;
            }
        } else {
            Credits hold_ic = 0;
            if (!safe_mul(rem, inst.lot_ic, hold_ic) ||
                !ov.release_ic_order(o.account_id, inst.id, hold_ic, "EXPIRED", o.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Expiry IC release failed.");
            }
        }
        book.remove_order(o);
        deltas[{inst.id, o.side, o.price_ticks}] = book.level_qty(o.side, o.price_ticks);
        o.cancelled_lots += rem;
        o.leaves_lots = 0;
        o.status = OrderStatus::CANCELLED;
        o.last_reason = "EXPIRED";
        cancelled_orders.push_back(o);
    }

    // 2. Expire RESERVED (un-dispatched) internal reservations directly to expired_ic;
    //    keep DISPATCHED internal reservations intact in call_ic! (§6.4 rule 2)
    std::vector<Reservation> expired_res;
    for (auto& [rid, r] : reservations_) {
        if (r.source == ReservationSource::INTERNAL && r.instrument_id == inst.id &&
            r.state == ReservationState::RESERVED) {
            if (!ov.release_ic_call(r.account_id, inst.id, r.reserved_ic, true, "EXPIRED_UNDISPATCHED", rid, err)) {
                return reject(env, err, "Failed expiring undispatched reservation.");
            }
            r.state = ReservationState::RELEASED;
            r.settled_expired_ic = r.reserved_ic;
            expired_res.push_back(r);
        }
    }

    // 3. Expire all free_ic across all accounts holding this instrument (sorted deterministically)
    std::set<std::string> holder_accts;
    for (const auto& [key, _] : ledger_.positions) {
        if (key.second == inst.id) holder_accts.insert(key.first);
    }
    for (const auto& [aid, iid] : ov.touched_positions()) {
        if (iid == inst.id) holder_accts.insert(aid);
    }

    std::vector<std::pair<std::string, Credits>> credit_expirations;
    Credits total_expired_now = 0;
    for (const auto& aid : holder_accts) {
        Credits exp_amt = 0;
        if (!ov.expire_free_ic(aid, inst.id, env.command_id, exp_amt, err)) {
            return reject(env, err, "Failed expiring free IC.");
        }
        if (exp_amt > 0) {
            credit_expirations.emplace_back(aid, exp_amt);
            total_expired_now += exp_amt;
        }
    }

    ov.commit();
    inst.status = InstrumentStatus::EXPIRED;
    inst.phase = MarketPhase::EXPIRED;
    inst.active_auction_id = std::nullopt;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";

    JsonObj ie;
    ie.add_str("instrument_id", inst.id);
    ie.add_str("phase", "EXPIRED");
    ie.add_int("effective_ms", env.ts_ms);
    ie.add_int("cancelled_orders", static_cast<std::int64_t>(cancelled_orders.size()));
    ie.add_int("expired_free_ic", total_expired_now);
    res.events.push_back(make_event(env, "InstrumentExpired", ie.finish()));

    for (const auto& o : cancelled_orders) {
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, "EXPIRED")));
    }
    for (const auto& r : expired_res) {
        JsonObj cr;
        cr.add_str("reservation_id", r.reservation_id);
        cr.add_str("task_id", r.task_id);
        cr.add_str("item_id", r.item_id);
        cr.add_str("reason", "EXPIRED_UNDISPATCHED");
        cr.add_int("expired_ic", r.reserved_ic);
        res.events.push_back(make_event(env, "CallReleased", cr.finish()));
    }
    for (const auto& [aid, amt] : credit_expirations) {
        JsonObj ce;
        ce.add_str("account_id", aid);
        ce.add_str("instrument_id", inst.id);
        ce.add_int("expired_ic", amt);
        res.events.push_back(make_event(env, "CreditExpired", ce.finish()));
    }
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);

    JsonObj rj;
    rj.add_str("instrument_id", inst.id);
    rj.add_int("cancelled_orders", static_cast<std::int64_t>(cancelled_orders.size()));
    rj.add_int("expired_free_ic", total_expired_now);
    res.result_json = rj.finish();
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_place_order(const CommandEnvelope& env, const PlaceOrderCmd& cmd) {
    return execute_order_tx(env, cmd, std::nullopt);
}

ApplyResult Engine::handle_replace_order(const CommandEnvelope& env, const ReplaceOrderCmd& cmd) {
    if (cmd.account_id != cmd.new_order.account_id) {
        return reject(env, "FORBIDDEN", "Replace account mismatch.");
    }
    return execute_order_tx(env, cmd.new_order, cmd.old_order_id);
}

ApplyResult Engine::execute_order_tx(const CommandEnvelope& env, const PlaceOrderCmd& cmd,
                                     const std::optional<std::string>& replace_old_order_id) {
    // Authorization check
    if (env.actor_role != "internal" && env.actor_role != "operator" && env.actor_id != cmd.account_id) {
        return reject(env, "FORBIDDEN", "Account mismatch with authenticated actor.");
    }

    // Account check
    const Account* acc_ptr = ledger_.find_account(cmd.account_id);
    if (!acc_ptr) return reject(env, "UNKNOWN_ACCOUNT", "Account does not exist.");
    if (!acc_ptr->active) return reject(env, "ACCOUNT_DISABLED", "Account is disabled.");

    // Rate limit check for user/strategy orders
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        if (!rate_limiter_.check_and_increment(cmd.account_id, env.ts_ms, risk_.max_commands_per_second)) {
            return reject(env, "RATE_LIMITED", "Account command rate limit exceeded.");
        }
    }

    // Instrument & expiry check
    auto iit = instruments_.find(cmd.instrument_id);
    if (iit == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument.");
    Instrument& inst = iit->second;
    if (inst.halted) return reject(env, "INSTRUMENT_HALTED", "Instrument is halted.");
    if (inst.status == InstrumentStatus::EXPIRED || inst.phase == MarketPhase::EXPIRED || env.ts_ms >= inst.expiry_ms) {
        return reject(env, "EXPIRED", "Instrument has expired.");
    }

    // Basic field checks
    if (cmd.client_order_id.empty()) return reject(env, "BAD_REQUEST", "client_order_id required.");
    if (client_order_index_.count({cmd.account_id, cmd.client_order_id})) {
        return reject(env, "DUPLICATE_CLIENT_ORDER_ID", "client_order_id already exists for this account.");
    }
    if (cmd.qty_lots <= 0 || cmd.qty_lots > risk_.max_qty_lots) {
        return reject(env, "BAD_QTY", "qty_lots out of allowed range.");
    }
    if (cmd.price_ticks <= 0 || cmd.price_ticks > risk_.max_price_ticks) {
        return reject(env, "BAD_TICK", "price_ticks out of allowed range (protection price required for MARKET).");
    }

    // Numeric overflow check before any math
    Money full_hold_u = 0;
    Credits full_hold_ic = 0;
    if (!notional_u(cmd.price_ticks, cmd.qty_lots, inst.tick_size_u, full_hold_u) ||
        !safe_mul(cmd.qty_lots, inst.lot_ic, full_hold_ic)) {
        return reject(env, "NUMERIC_OVERFLOW", "Order notional or IC exceeds safe integer range.");
    }

    // Phase / Type / TIF / post_only validation (§5.1)
    if (inst.phase == MarketPhase::CLOB) {
        if (cmd.type == OrderType::LIMIT) {
            if (cmd.tif == TimeInForce::BATCH) {
                return reject(env, "WRONG_PHASE", "BATCH orders only allowed during FBA.");
            }
            if (cmd.post_only && cmd.tif != TimeInForce::GTC) {
                return reject(env, "BAD_TIF", "post_only is only allowed with LIMIT GTC.");
            }
        } else {  // MARKET
            if (cmd.tif != TimeInForce::IOC || cmd.post_only) {
                return reject(env, "BAD_TIF", "MARKET orders require tif=IOC and post_only=false.");
            }
        }
    } else if (inst.phase == MarketPhase::FBA) {
        if (cmd.type != OrderType::LIMIT || cmd.tif != TimeInForce::BATCH || cmd.post_only) {
            return reject(env, "WRONG_PHASE", "FBA phase only accepts LIMIT BATCH orders with post_only=false.");
        }
    }

    // Replace old order validation
    const Order* old_order_ptr = nullptr;
    if (replace_old_order_id.has_value()) {
        auto oit = orders_.find(*replace_old_order_id);
        if (oit == orders_.end()) return reject(env, "UNKNOWN_ORDER", "Old order not found.");
        if (oit->second.account_id != cmd.account_id) return reject(env, "FORBIDDEN", "Cannot replace another account's order.");
        if (!oit->second.is_active()) return reject(env, "ORDER_TERMINAL", "Cannot replace terminal order.");
        if (oit->second.instrument_id != cmd.instrument_id) {
            return reject(env, "WRONG_INSTRUMENT", "Replace cannot change instrument.");
        }
        old_order_ptr = &oit->second;
    }

    // Task validation
    Task* task_ptr = nullptr;
    if (cmd.task_id.has_value()) {
        auto tit = tasks_.find(*cmd.task_id);
        if (tit == tasks_.end()) return reject(env, "UNKNOWN_TASK", "Task not found.");
        task_ptr = &tit->second;
        if (task_ptr->account_id != cmd.account_id) return reject(env, "FORBIDDEN", "Task belongs to another account.");
        if (!task_ptr->accepts_new_orders() || env.ts_ms >= task_ptr->deadline_ms) {
            return reject(env, "TASK_CLOSED", "Task is closed or past deadline.");
        }
        if (cmd.plan_version.has_value() && *cmd.plan_version != task_ptr->plan_version) {
            return reject(env, "STALE_PLAN", "Child order plan_version is stale.");
        }
        if (!task_ptr->allowed_instruments.empty() &&
            std::find(task_ptr->allowed_instruments.begin(), task_ptr->allowed_instruments.end(), cmd.instrument_id) ==
                task_ptr->allowed_instruments.end()) {
            return reject(env, "INVALID_INSTRUMENT", "Instrument not allowed by task whitelist.");
        }
    }

    // Open order limit across all books
    std::int64_t total_open_for_acct = 0;
    for (const auto& [_, b] : books_) {
        auto ait = b.account_orders.find(cmd.account_id);
        if (ait != b.account_orders.end()) total_open_for_acct += static_cast<std::int64_t>(ait->second.size());
    }
    if (old_order_ptr != nullptr) total_open_for_acct -= 1;
    if ((cmd.tif == TimeInForce::GTC || cmd.tif == TimeInForce::BATCH) &&
        total_open_for_acct >= risk_.max_open_orders_per_account) {
        return reject(env, "OPEN_ORDER_LIMIT", "Account max open orders limit reached.");
    }

    OrderBook& book = books_.at(cmd.instrument_id);

    // Stage transactional ledger overlay
    LedgerOverlay ov(ledger_);
    std::string err;
    std::map<std::string, std::pair<Money, Money>> task_deltas;  // task_id -> (spent_delta, committed_delta)

    // Stage releasing old order hold if ReplaceOrder
    if (old_order_ptr != nullptr) {
        Lots old_rem = old_order_ptr->leaves_lots;
        if (old_order_ptr->side == Side::BUY) {
            Money old_hold_u = 0;
            if (!notional_u(old_order_ptr->price_ticks, old_rem, inst.tick_size_u, old_hold_u) ||
                !ov.release_cash_order(old_order_ptr->account_id, old_hold_u, "REPLACED", old_order_ptr->order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed staging old order release.");
            }
            if (old_order_ptr->task_id.has_value()) {
                task_deltas[*old_order_ptr->task_id].second -= old_hold_u;
            }
        } else {
            Credits old_hold_ic = 0;
            if (!safe_mul(old_rem, inst.lot_ic, old_hold_ic) ||
                !ov.release_ic_order(old_order_ptr->account_id, inst.id, old_hold_ic, "REPLACED",
                                     old_order_ptr->order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed staging old IC release.");
            }
        }
    }

    // FBA single-side check (ignoring old_order_ptr if replacing)
    if (inst.phase == MarketPhase::FBA) {
        Side opp = (cmd.side == Side::BUY) ? Side::SELL : Side::BUY;
        auto ait = book.account_orders.find(cmd.account_id);
        if (ait != book.account_orders.end()) {
            for (const auto& oid : ait->second) {
                if (old_order_ptr && oid == old_order_ptr->order_id) continue;
                const auto& o = orders_.at(oid);
                if (o.side == opp && o.is_active()) {
                    return reject(env, "BATCH_SIDE_CONFLICT",
                                  "Account may only hold orders on one side per instrument during FBA.");
                }
            }
        }
    }

    // CLOB post_only cross check (excluding old_order_ptr if replacing)
    if (inst.phase == MarketPhase::CLOB && cmd.post_only) {
        if (cmd.side == Side::BUY) {
            for (const auto& [px, lvl] : book.asks) {
                bool has_other = false;
                for (const auto& oid : lvl.queue) {
                    if (!old_order_ptr || oid != old_order_ptr->order_id) {
                        has_other = true;
                        break;
                    }
                }
                if (has_other) {
                    if (cmd.price_ticks >= px) {
                        return reject(env, "POST_ONLY_CROSS", "Post-only buy would cross best ask.");
                    }
                    break;
                }
            }
        } else {
            for (const auto& [px, lvl] : book.bids) {
                bool has_other = false;
                for (const auto& oid : lvl.queue) {
                    if (!old_order_ptr || oid != old_order_ptr->order_id) {
                        has_other = true;
                        break;
                    }
                }
                if (has_other) {
                    if (cmd.price_ticks <= px) {
                        return reject(env, "POST_ONLY_CROSS", "Post-only sell would cross best bid.");
                    }
                    break;
                }
            }
        }
    }

    // Task budget check for buy orders
    if (task_ptr && cmd.side == Side::BUY) {
        Money cur_spent = task_ptr->spent_u + task_deltas[task_ptr->task_id].first;
        Money cur_committed = task_ptr->committed_u + task_deltas[task_ptr->task_id].second;
        Money total_after = 0;
        if (!safe_add(cur_spent, cur_committed, total_after) || !safe_add(total_after, full_hold_u, total_after)) {
            return reject(env, "NUMERIC_OVERFLOW", "Task budget sum overflow.");
        }
        if (total_after > task_ptr->budget_u) {
            JsonObj det;
            det.add_int("required_u", full_hold_u);
            det.add_int("budget_left_u", task_ptr->budget_u - (cur_spent + cur_committed));
            return reject(env, "BUDGET_EXCEEDED", "Task budget insufficient for child buy order.", det.finish());
        }
        task_deltas[task_ptr->task_id].second += full_hold_u;
    }

    // Stage full hold for new order
    std::string new_order_id = format_id("o-", next_order_num_);
    if (cmd.side == Side::BUY) {
        const Account* staged_acc = ov.find_account(cmd.account_id);
        Money avail = staged_acc ? staged_acc->cash_free_u : 0;
        if (!ov.hold_cash_order(cmd.account_id, full_hold_u, new_order_id, err)) {
            JsonObj det;
            det.add_int("required_u", full_hold_u);
            det.add_int("available_u", avail);
            return reject(env, err, "Insufficient free cash to hold buy order.", det.finish());
        }
    } else {
        const Position* staged_pos = ov.find_position(cmd.account_id, cmd.instrument_id);
        Credits avail_ic = staged_pos ? staged_pos->free_ic : 0;
        if (!ov.hold_ic_order(cmd.account_id, cmd.instrument_id, full_hold_ic, new_order_id, err)) {
            JsonObj det;
            det.add_int("required_ic", full_hold_ic);
            det.add_int("available_ic", avail_ic);
            return reject(env, err, "Insufficient free IC to hold sell order.", det.finish());
        }
    }

    // Construct new order
    Order incoming;
    incoming.order_id = new_order_id;
    incoming.client_order_id = cmd.client_order_id;
    incoming.account_id = cmd.account_id;
    incoming.instrument_id = cmd.instrument_id;
    incoming.side = cmd.side;
    incoming.type = cmd.type;
    incoming.tif = cmd.tif;
    incoming.post_only = cmd.post_only;
    incoming.price_ticks = cmd.price_ticks;
    incoming.qty_lots = cmd.qty_lots;
    incoming.leaves_lots = cmd.qty_lots;
    incoming.accepted_ts_ms = env.ts_ms;
    incoming.status = OrderStatus::OPEN;
    incoming.task_id = cmd.task_id;
    incoming.decision_id = cmd.decision_id;
    incoming.plan_version = cmd.plan_version;
    if (inst.phase == MarketPhase::FBA) {
        incoming.auction_id = inst.active_auction_id;
    }

    // Match in CLOB phase
    struct StagedFill {
        Trade trade;
        std::string resting_oid;
        Lots fill_lots;
    };
    std::vector<StagedFill> staged_fills;
    bool hit_stp = false;
    bool had_opposite = false;
    bool stopped_by_price = false;

    if (inst.phase == MarketPhase::CLOB) {
        auto match_against = [&](auto& opp_levels) -> bool {
            for (const auto& [px, lvl] : opp_levels) {
                // Check if level has any order other than old_order_ptr
                bool level_has_live = false;
                for (const auto& oid : lvl.queue) {
                    if (!old_order_ptr || oid != old_order_ptr->order_id) {
                        level_has_live = true;
                        break;
                    }
                }
                if (!level_has_live) continue;
                had_opposite = true;

                bool price_ok = (cmd.side == Side::BUY) ? (px <= cmd.price_ticks) : (px >= cmd.price_ticks);
                if (!price_ok) {
                    stopped_by_price = true;
                    break;
                }

                for (const auto& oid : lvl.queue) {
                    if (old_order_ptr && oid == old_order_ptr->order_id) continue;
                    if (incoming.leaves_lots == 0) break;
                    const Order& resting = orders_.at(oid);
                    if (resting.account_id == incoming.account_id) {
                        hit_stp = true;
                        return true;
                    }
                    Lots fill = std::min(resting.leaves_lots, incoming.leaves_lots);
                    Money fill_u = 0, buyer_held_u = 0;
                    Credits qty_ic = 0;
                    Tick buyer_limit = (cmd.side == Side::BUY) ? incoming.price_ticks : resting.price_ticks;
                    if (!notional_u(px, fill, inst.tick_size_u, fill_u) ||
                        !notional_u(buyer_limit, fill, inst.tick_size_u, buyer_held_u) ||
                        !safe_mul(fill, inst.lot_ic, qty_ic)) {
                        err = "NUMERIC_OVERFLOW";
                        return false;
                    }
                    std::string buyer_id = (cmd.side == Side::BUY) ? incoming.account_id : resting.account_id;
                    std::string seller_id = (cmd.side == Side::BUY) ? resting.account_id : incoming.account_id;
                    std::string tid = format_id("t-", next_trade_num_ + static_cast<std::int64_t>(staged_fills.size()));

                    if (!ov.settle_trade(buyer_id, seller_id, inst.id, buyer_held_u, fill_u, qty_ic, tid, err)) {
                        return false;
                    }
                    // Update buyer's task budget if buyer order belongs to a task
                    const std::optional<std::string>& buyer_task =
                        (cmd.side == Side::BUY) ? incoming.task_id : resting.task_id;
                    if (buyer_task.has_value()) {
                        task_deltas[*buyer_task].first += fill_u;
                        task_deltas[*buyer_task].second -= buyer_held_u;
                    }

                    Trade tr;
                    tr.trade_id = tid;
                    tr.instrument_id = inst.id;
                    tr.buy_order_id = (cmd.side == Side::BUY) ? incoming.order_id : resting.order_id;
                    tr.sell_order_id = (cmd.side == Side::BUY) ? resting.order_id : incoming.order_id;
                    tr.buyer_account_id = buyer_id;
                    tr.seller_account_id = seller_id;
                    tr.px_ticks = px;
                    tr.qty_lots = fill;
                    tr.turnover_u = fill_u;
                    tr.aggressor = to_string(cmd.side);
                    tr.ts_ms = env.ts_ms;

                    staged_fills.push_back(StagedFill{std::move(tr), resting.order_id, fill});
                    incoming.filled_lots += fill;
                    incoming.leaves_lots -= fill;
                }
                if (incoming.leaves_lots == 0 || hit_stp) break;
            }
            return true;
        };

        bool ok = (cmd.side == Side::BUY) ? match_against(book.asks) : match_against(book.bids);
        if (!ok) {
            return reject(env, err.empty() ? "MATCH_ERROR" : err, "Failed during CLOB matching.");
        }

        // FOK check: abandon entire plan if not 100% filled!
        if (cmd.tif == TimeInForce::FOK && incoming.leaves_lots > 0) {
            JsonObj det;
            det.add_bool("self_trade_prevented", hit_stp);
            det.add_int("unfilled_lots", incoming.leaves_lots);
            return reject(env, "FOK_UNFILLED", "FOK order could not be filled in full.", det.finish());
        }
    }

    // Decide fate of incoming remainder
    bool should_rest = false;
    std::string cancel_reason;
    if (incoming.leaves_lots == 0) {
        incoming.status = OrderStatus::FILLED;
        incoming.last_reason = "FILLED";
    } else if (inst.phase == MarketPhase::FBA) {
        should_rest = true;
        incoming.status = OrderStatus::OPEN;
    } else if (cmd.tif == TimeInForce::GTC && !hit_stp) {
        should_rest = true;
        incoming.status = (incoming.filled_lots > 0) ? OrderStatus::PARTIALLY_FILLED : OrderStatus::OPEN;
    } else {
        // Cancel remainder (IOC / MARKET / GTC-STP)
        should_rest = false;
        if (hit_stp) cancel_reason = "SELF_TRADE";
        else if (stopped_by_price) cancel_reason = "PRICE_LIMIT";
        else if (!had_opposite || incoming.filled_lots == 0) cancel_reason = "NO_LIQUIDITY";
        else cancel_reason = "IOC_REMAINDER";

        Lots rem = incoming.leaves_lots;
        if (cmd.side == Side::BUY) {
            Money rem_u = 0;
            if (!notional_u(incoming.price_ticks, rem, inst.tick_size_u, rem_u) ||
                !ov.release_cash_order(incoming.account_id, rem_u, cancel_reason, incoming.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing remaining buy hold.");
            }
            if (incoming.task_id.has_value()) {
                task_deltas[*incoming.task_id].second -= rem_u;
            }
        } else {
            Credits rem_ic = 0;
            if (!safe_mul(rem, inst.lot_ic, rem_ic) ||
                !ov.release_ic_order(incoming.account_id, inst.id, rem_ic, cancel_reason, incoming.order_id, err)) {
                return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing remaining sell hold.");
            }
        }
        incoming.cancelled_lots = rem;
        incoming.leaves_lots = 0;
        incoming.status = OrderStatus::CANCELLED;
        incoming.last_reason = cancel_reason;
    }

    // === ATOMIC COMMIT ===
    ov.commit();
    next_order_num_ += 1;
    next_trade_num_ += static_cast<std::int64_t>(staged_fills.size());

    for (const auto& [tid, delta] : task_deltas) {
        auto tit = tasks_.find(tid);
        if (tit != tasks_.end()) {
            tit->second.spent_u += delta.first;
            tit->second.committed_u += delta.second;
        }
    }

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;

    // 1. Apply old order cancellation if ReplaceOrder
    if (old_order_ptr != nullptr) {
        Order& old_o = orders_.at(*replace_old_order_id);
        Lots old_rem = old_o.leaves_lots;
        book.remove_order(old_o);
        deltas[{inst.id, old_o.side, old_o.price_ticks}] = book.level_qty(old_o.side, old_o.price_ticks);
        old_o.cancelled_lots += old_rem;
        old_o.leaves_lots = 0;
        old_o.status = OrderStatus::CANCELLED;
        old_o.last_reason = "REPLACED";
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(old_o, "REPLACED")));
    }

    // 2. Emit OrderAccepted (gives incoming.accepted_seq)
    incoming.accepted_seq = last_seq_ + 1;
    Order accepted_snapshot = incoming;
    accepted_snapshot.filled_lots = 0;
    accepted_snapshot.cancelled_lots = 0;
    accepted_snapshot.leaves_lots = incoming.qty_lots;
    accepted_snapshot.status = OrderStatus::OPEN;
    res.events.push_back(make_event(env, "OrderAccepted", serialize_order_json(accepted_snapshot)));

    // 3. Apply staged fills to resting orders and emit TradeExecuted + OrderUpdated
    std::vector<std::string> trade_ids;
    for (auto& sf : staged_fills) {
        Order& ro = orders_.at(sf.resting_oid);
        if (sf.fill_lots == ro.leaves_lots) {
            book.remove_order(ro);
            ro.filled_lots += sf.fill_lots;
            ro.leaves_lots = 0;
            ro.status = OrderStatus::FILLED;
            ro.last_reason = "FILLED";
        } else {
            book.reduce_order_qty(ro.order_id, sf.fill_lots);
            ro.filled_lots += sf.fill_lots;
            ro.leaves_lots -= sf.fill_lots;
            ro.status = OrderStatus::PARTIALLY_FILLED;
            ro.last_reason = "PARTIALLY_FILLED";
        }
        deltas[{inst.id, ro.side, ro.price_ticks}] = book.level_qty(ro.side, ro.price_ticks);
        inst.last_trade_ticks = sf.trade.px_ticks;

        auto tev = make_event(env, "TradeExecuted", serialize_trade_json(sf.trade));
        sf.trade.seq = tev.seq;
        trade_ids.push_back(sf.trade.trade_id);
        res.events.push_back(std::move(tev));
        res.events.push_back(make_event(env, "OrderUpdated", serialize_order_update_json(ro, ro.last_reason)));
    }

    // 4. Persist incoming order & enqueue if resting
    orders_.emplace(incoming.order_id, incoming);
    client_order_index_[{incoming.account_id, incoming.client_order_id}] = incoming.order_id;
    if (should_rest) {
        book.add_order(incoming);
        deltas[{inst.id, incoming.side, incoming.price_ticks}] = book.level_qty(incoming.side, incoming.price_ticks);
        if (incoming.filled_lots > 0) {
            res.events.push_back(
                make_event(env, "OrderUpdated", serialize_order_update_json(incoming, "PARTIALLY_FILLED")));
        }
    } else if (incoming.status == OrderStatus::FILLED) {
        res.events.push_back(make_event(env, "OrderUpdated", serialize_order_update_json(incoming, "FILLED")));
    } else if (incoming.status == OrderStatus::CANCELLED) {
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(incoming, cancel_reason)));
    }

    // 5. Ledger, balance, book delta events
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);

    // 6. Build response result JSON matching §10.3
    Money cash_held_u = 0;
    Credits ic_held = 0;
    if (incoming.leaves_lots > 0) {
        if (incoming.side == Side::BUY) notional_u(incoming.price_ticks, incoming.leaves_lots, inst.tick_size_u, cash_held_u);
        else safe_mul(incoming.leaves_lots, inst.lot_ic, ic_held);
    }
    JsonObj rj;
    rj.add_str("order_id", incoming.order_id);
    rj.add_str("client_order_id", incoming.client_order_id);
    rj.add_str("status", to_string(incoming.status));
    rj.add_int("filled_lots", incoming.filled_lots);
    rj.add_int("cancelled_lots", incoming.cancelled_lots);
    rj.add_int("leaves_lots", incoming.leaves_lots);
    rj.add_int("cash_held_u", cash_held_u);
    rj.add_int("ic_held", ic_held);
    if (!incoming.last_reason.empty()) rj.add_str("reason", incoming.last_reason);
    std::string tids = "[";
    for (std::size_t i = 0; i < trade_ids.size(); ++i) {
        if (i) tids.push_back(',');
        tids.append(json_str(trade_ids[i]));
    }
    tids.push_back(']');
    rj.add_raw("trade_ids", tids);
    if (replace_old_order_id.has_value()) {
        rj.add_str("replaced_order_id", *replace_old_order_id);
    }
    res.result_json = rj.finish();

    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_cancel_order(const CommandEnvelope& env, const CancelOrderCmd& cmd) {
    auto oit = orders_.find(cmd.order_id);
    if (oit == orders_.end()) return reject(env, "UNKNOWN_ORDER", "Order not found.");
    Order& o = oit->second;

    if (env.actor_role != "internal" && env.actor_role != "operator") {
        if (env.actor_id != o.account_id || cmd.account_id != o.account_id) {
            return reject(env, "FORBIDDEN", "Cannot cancel another account's order.");
        }
    } else if (!cmd.account_id.empty() && cmd.account_id != o.account_id) {
        return reject(env, "FORBIDDEN", "Cancel account_id mismatch.");
    }

    if (!o.is_active()) {
        return reject(env, "ORDER_TERMINAL", "Order is already in terminal state.", serialize_order_json(o));
    }

    const Instrument& inst = instruments_.at(o.instrument_id);
    OrderBook& book = books_.at(o.instrument_id);
    LedgerOverlay ov(ledger_);
    std::string err;
    Lots rem = o.leaves_lots;

    if (o.side == Side::BUY) {
        Money rel_u = 0;
        if (!notional_u(o.price_ticks, rem, inst.tick_size_u, rel_u) ||
            !ov.release_cash_order(o.account_id, rel_u, cmd.reason, o.order_id, err)) {
            return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing cash hold on cancel.");
        }
        if (o.task_id.has_value()) {
            auto tit = tasks_.find(*o.task_id);
            if (tit != tasks_.end()) tit->second.committed_u -= rel_u;
        }
    } else {
        Credits rel_ic = 0;
        if (!safe_mul(rem, inst.lot_ic, rel_ic) ||
            !ov.release_ic_order(o.account_id, inst.id, rel_ic, cmd.reason, o.order_id, err)) {
            return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing IC hold on cancel.");
        }
    }

    ov.commit();
    book.remove_order(o);
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;
    deltas[{inst.id, o.side, o.price_ticks}] = book.level_qty(o.side, o.price_ticks);

    o.cancelled_lots += rem;
    o.leaves_lots = 0;
    o.status = OrderStatus::CANCELLED;
    o.last_reason = cmd.reason;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, cmd.reason)));
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);
    res.result_json = serialize_order_json(o);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_create_task(const CommandEnvelope& env, const CreateTaskCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator" && env.actor_id != cmd.account_id) {
        return reject(env, "FORBIDDEN", "Cannot create task for another account.");
    }
    const Account* acc = ledger_.find_account(cmd.account_id);
    if (!acc || !acc->active) return reject(env, "ACCOUNT_DISABLED", "Account missing or disabled.");
    if (cmd.task_id.empty() || tasks_.count(cmd.task_id)) return reject(env, "DUPLICATE_TASK", "Duplicate or empty task_id.");
    if (cmd.target_count <= 0 || cmd.target_count > 10000) return reject(env, "BAD_TARGET_COUNT", "target_count must be 1..10000.");
    if (cmd.budget_u <= 0 || cmd.budget_u > MAX_SAFE_INT) return reject(env, "BAD_BUDGET", "budget_u must be positive.");
    if (cmd.deadline_ms <= env.ts_ms) return reject(env, "BAD_DEADLINE", "deadline_ms must be in the future.");
    if (cmd.quality_min_bps < 0 || cmd.quality_min_bps > 10000) return reject(env, "BAD_QUALITY", "quality_min_bps must be 0..10000.");
    if (cmd.max_parallel <= 0 || cmd.max_child_lots <= 0) return reject(env, "BAD_REQUEST", "max_parallel and max_child_lots must be > 0.");
    if (cmd.max_price_ticks.has_value() && (*cmd.max_price_ticks <= 0 || *cmd.max_price_ticks > risk_.max_price_ticks)) {
        return reject(env, "BAD_TICK", "max_price_ticks out of bounds.");
    }
    for (const auto& iid : cmd.allowed_instruments) {
        if (!instruments_.count(iid)) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument in task whitelist: " + iid);
    }

    Task t;
    t.task_id = cmd.task_id;
    t.client_task_id = cmd.client_task_id;
    t.account_id = cmd.account_id;
    t.kind = cmd.kind;
    t.workload_id = cmd.workload_id;
    t.target_count = cmd.target_count;
    t.budget_u = cmd.budget_u;
    t.deadline_ms = cmd.deadline_ms;
    t.plan_version = 1;
    t.state = TaskState::CREATED;
    t.policy = cmd.policy;
    t.quality_min_bps = cmd.quality_min_bps;
    t.allow_external = cmd.allow_external;
    t.allow_switch = cmd.allow_switch;
    t.max_parallel = cmd.max_parallel;
    t.max_child_lots = cmd.max_child_lots;
    t.slippage_bps = cmd.slippage_bps;
    t.max_price_ticks = cmd.max_price_ticks;
    t.auto_sell_surplus = cmd.auto_sell_surplus;
    t.allowed_instruments = cmd.allowed_instruments;
    t.allowed_external_models = cmd.allowed_external_models;
    tasks_.emplace(t.task_id, t);

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    res.events.push_back(make_event(env, "TaskCreated", serialize_task_json(t)));
    res.result_json = serialize_task_json(t);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_stop_task(const CommandEnvelope& env, const StopTaskCmd& cmd) {
    auto tit = tasks_.find(cmd.task_id);
    if (tit == tasks_.end()) return reject(env, "UNKNOWN_TASK", "Task not found.");
    Task& t = tit->second;
    if (env.actor_role != "internal" && env.actor_role != "operator" && env.actor_id != t.account_id) {
        return reject(env, "FORBIDDEN", "Cannot stop another account's task.");
    }

    LedgerOverlay ov(ledger_);
    std::string err;
    std::vector<Order> cancelled_orders;
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;

    // Cancel all active child orders of this task across all instruments (sorted by accepted_seq)
    for (auto& [iid, book] : books_) {
        const Instrument& inst = instruments_.at(iid);
        auto oids = book.active_order_ids_for_task(t.task_id, orders_);
        for (const auto& oid : oids) {
            Order& o = orders_.at(oid);
            Lots rem = o.leaves_lots;
            if (o.side == Side::BUY) {
                Money rel_u = 0;
                if (!notional_u(o.price_ticks, rem, inst.tick_size_u, rel_u) ||
                    !ov.release_cash_order(o.account_id, rel_u, cmd.reason, o.order_id, err)) {
                    return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing child buy hold.");
                }
                t.committed_u -= rel_u;
            } else {
                Credits rel_ic = 0;
                if (!safe_mul(rem, inst.lot_ic, rel_ic) ||
                    !ov.release_ic_order(o.account_id, inst.id, rel_ic, cmd.reason, o.order_id, err)) {
                    return reject(env, err.empty() ? "NUMERIC_OVERFLOW" : err, "Failed releasing child sell hold.");
                }
            }
            book.remove_order(o);
            deltas[{inst.id, o.side, o.price_ticks}] = book.level_qty(o.side, o.price_ticks);
            o.cancelled_lots += rem;
            o.leaves_lots = 0;
            o.status = OrderStatus::CANCELLED;
            o.last_reason = cmd.reason;
            cancelled_orders.push_back(o);
        }
    }

    // Release any RESERVED (un-dispatched) reservations belonging to this task
    std::vector<Reservation> released_res;
    for (auto& [rid, r] : reservations_) {
        if (r.task_id == t.task_id && r.state == ReservationState::RESERVED) {
            if (r.source == ReservationSource::INTERNAL && r.instrument_id.has_value()) {
                const Instrument& inst = instruments_.at(*r.instrument_id);
                bool exp = (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms);
                if (!ov.release_ic_call(r.account_id, inst.id, r.reserved_ic, exp, cmd.reason, rid, err)) {
                    return reject(env, err, "Failed releasing undispatched internal reservation.");
                }
                r.settled_released_ic = exp ? 0 : r.reserved_ic;
                r.settled_expired_ic = exp ? r.reserved_ic : 0;
            } else if (r.source == ReservationSource::EXTERNAL) {
                if (!ov.release_cash_call(r.account_id, r.reserved_u, cmd.reason, rid, err)) {
                    return reject(env, err, "Failed releasing undispatched external reservation.");
                }
                t.committed_u -= r.reserved_u;
            }
            r.state = ReservationState::RELEASED;
            released_res.push_back(r);
        }
    }

    ov.commit();
    if (cmd.completed_count.has_value()) t.completed_count = *cmd.completed_count;
    if (cmd.late_count.has_value()) t.late_count = *cmd.late_count;

    // Check if any DISPATCHED or PENDING_RECONCILIATION calls still exist -> keep DRAINING unless explicitly forced
    bool has_inflight = false;
    for (const auto& [_, r] : reservations_) {
        if (r.task_id == t.task_id &&
            (r.state == ReservationState::DISPATCHED || r.state == ReservationState::PENDING_RECONCILIATION)) {
            has_inflight = true;
            break;
        }
    }
    if (has_inflight && cmd.target_state != TaskState::DRAINING) {
        t.state = TaskState::DRAINING;
    } else {
        t.state = cmd.target_state;
    }
    t.last_reason = cmd.reason;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    for (const auto& o : cancelled_orders) {
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, cmd.reason)));
    }
    for (const auto& r : released_res) {
        JsonObj cr;
        cr.add_str("reservation_id", r.reservation_id);
        cr.add_str("task_id", r.task_id);
        cr.add_str("item_id", r.item_id);
        cr.add_str("reason", cmd.reason);
        res.events.push_back(make_event(env, "CallReleased", cr.finish()));
    }
    JsonObj tu;
    tu.add_str("task_id", t.task_id);
    tu.add_int("plan_version", t.plan_version);
    tu.add_str("state", to_string(t.state));
    tu.add_int("completed_count", t.completed_count);
    tu.add_int("late_count", t.late_count);
    tu.add_int("spent_u", t.spent_u);
    tu.add_int("committed_u", t.committed_u);
    tu.add_str("reason_code", cmd.reason);
    res.events.push_back(make_event(env, "TaskUpdated", tu.finish()));
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);
    res.result_json = serialize_task_json(t);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_set_plan(const CommandEnvelope& env, const SetPlanCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator" && env.actor_id != cmd.account_id) {
        return reject(env, "FORBIDDEN", "Cannot update plan for another account.");
    }
    auto tit = tasks_.find(cmd.task_id);
    if (tit == tasks_.end()) return reject(env, "UNKNOWN_TASK", "Task not found.");
    Task& t = tit->second;
    if (t.is_terminal()) return reject(env, "TASK_TERMINAL", "Task is already terminal.");
    if (cmd.plan_version < t.plan_version) return reject(env, "STALE_PLAN", "plan_version cannot decrease.");
    t.plan_version = cmd.plan_version;
    t.state = cmd.state;
    t.last_reason = cmd.reason_code;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj ps;
    ps.add_str("task_id", t.task_id);
    ps.add_int("plan_version", t.plan_version);
    ps.add_str("state", to_string(t.state));
    ps.add_str("reason_code", cmd.reason_code);
    res.events.push_back(make_event(env, "PlanSelected", ps.finish()));
    JsonObj tu;
    tu.add_str("task_id", t.task_id);
    tu.add_int("plan_version", t.plan_version);
    tu.add_str("state", to_string(t.state));
    tu.add_int("completed_count", t.completed_count);
    tu.add_int("late_count", t.late_count);
    tu.add_int("spent_u", t.spent_u);
    tu.add_int("committed_u", t.committed_u);
    tu.add_str("reason_code", cmd.reason_code);
    res.events.push_back(make_event(env, "TaskUpdated", tu.finish()));
    res.result_json = serialize_task_json(t);
    return res;
}

ApplyResult Engine::handle_reserve_call(const CommandEnvelope& env, const ReserveCallCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "ReserveCall requires trusted internal executor.");
    const Account* acc = ledger_.find_account(cmd.account_id);
    if (!acc || !acc->active) return reject(env, "ACCOUNT_DISABLED", "Account missing or disabled.");
    if (cmd.reservation_id.empty() || reservations_.count(cmd.reservation_id)) {
        return reject(env, "DUPLICATE_RESERVATION", "Duplicate or empty reservation_id.");
    }
    if (count_active_reservations(cmd.account_id) >= risk_.max_reservations_per_account) {
        return reject(env, "RESERVATION_LIMIT", "Account active reservation limit reached.");
    }

    Task* task_ptr = nullptr;
    if (!cmd.task_id.empty()) {
        auto tit = tasks_.find(cmd.task_id);
        if (tit == tasks_.end()) return reject(env, "UNKNOWN_TASK", "Task not found.");
        task_ptr = &tit->second;
        if (task_ptr->account_id != cmd.account_id) return reject(env, "FORBIDDEN", "Task owner mismatch.");
        if (!task_ptr->accepts_new_orders() || env.ts_ms >= task_ptr->deadline_ms) {
            return reject(env, "TASK_CLOSED", "Task is closed or past deadline.");
        }
        if (has_pending_item_reservation(cmd.task_id, cmd.item_id)) {
            return reject(env, "ITEM_ALREADY_RESERVED", "Task item already has a pending reservation.");
        }
    }

    LedgerOverlay ov(ledger_);
    std::string err;

    if (cmd.source == ReservationSource::INTERNAL) {
        if (!cmd.instrument_id.has_value()) return reject(env, "UNKNOWN_INSTRUMENT", "Internal call requires instrument_id.");
        auto iit = instruments_.find(*cmd.instrument_id);
        if (iit == instruments_.end()) return reject(env, "UNKNOWN_INSTRUMENT", "Unknown instrument.");
        const Instrument& inst = iit->second;
        if (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms) {
            return reject(env, "EXPIRED", "Instrument expired; cannot reserve internal call.");
        }
        if (cmd.reserved_ic < 0) return reject(env, "BAD_QTY", "reserved_ic must be non-negative.");
        if (!ov.reserve_ic_call(cmd.account_id, inst.id, cmd.reserved_ic, cmd.reservation_id, err)) {
            return reject(env, err, "Insufficient free IC to reserve call.");
        }
    } else {
        if (cmd.reserved_u < 0) return reject(env, "BAD_AMOUNT", "reserved_u must be non-negative.");
        if (task_ptr) {
            if (!task_ptr->allow_external) {
                return reject(env, "EXTERNAL_DISABLED", "External fallback is disabled on this task.");
            }
            Money after = 0;
            if (!safe_add(task_ptr->spent_u, task_ptr->committed_u, after) || !safe_add(after, cmd.reserved_u, after)) {
                return reject(env, "NUMERIC_OVERFLOW", "Task budget overflow.");
            }
            if (after > task_ptr->budget_u) {
                JsonObj det;
                det.add_int("required_u", cmd.reserved_u);
                det.add_int("budget_left_u", task_ptr->budget_u - (task_ptr->spent_u + task_ptr->committed_u));
                return reject(env, "BUDGET_EXCEEDED", "Task budget insufficient for external call.", det.finish());
            }
        }
        if (!ov.reserve_cash_call(cmd.account_id, cmd.reserved_u, cmd.reservation_id, err)) {
            return reject(env, err, "Insufficient free cash for external call reservation.");
        }
    }

    ov.commit();
    if (task_ptr && cmd.source == ReservationSource::EXTERNAL) {
        task_ptr->committed_u += cmd.reserved_u;
    }

    Reservation r;
    r.reservation_id = cmd.reservation_id;
    r.account_id = cmd.account_id;
    r.task_id = cmd.task_id;
    r.item_id = cmd.item_id;
    r.attempt = cmd.attempt;
    r.source = cmd.source;
    r.instrument_id = cmd.instrument_id;
    r.endpoint_id = cmd.endpoint_id;
    r.quote_id = cmd.quote_id;
    r.reserved_ic = cmd.reserved_ic;
    r.reserved_u = cmd.reserved_u;
    r.input_upper = cmd.input_upper;
    r.output_cap = cmd.output_cap;
    r.expires_at_ms = cmd.expires_at_ms;
    r.state = ReservationState::RESERVED;
    reservations_.emplace(r.reservation_id, r);

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    res.events.push_back(make_event(env, "CallReserved", serialize_reservation_json(r)));
    append_ledger_and_balance_events(env, ov, res.events);
    res.result_json = serialize_reservation_json(r);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_mark_dispatched(const CommandEnvelope& env, const MarkDispatchedCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "MarkDispatched requires internal role.");
    auto rit = reservations_.find(cmd.reservation_id);
    if (rit == reservations_.end()) return reject(env, "UNKNOWN_RESERVATION", "Reservation not found.");
    Reservation& r = rit->second;
    if (r.state != ReservationState::RESERVED) {
        return reject(env, "INVALID_RESERVATION_STATE", "Reservation is not in RESERVED state.");
    }
    if (!cmd.endpoint_id.empty() && cmd.endpoint_id != r.endpoint_id) {
        return reject(env, "ENDPOINT_MISMATCH", "Dispatch endpoint mismatch.");
    }
    if (r.source == ReservationSource::INTERNAL && r.instrument_id.has_value()) {
        const Instrument& inst = instruments_.at(*r.instrument_id);
        if (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms) {
            return reject(env, "EXPIRED", "Instrument expired; cannot dispatch undispatched call.");
        }
    }
    r.state = ReservationState::DISPATCHED;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj cd;
    cd.add_str("reservation_id", r.reservation_id);
    cd.add_str("task_id", r.task_id);
    cd.add_str("item_id", r.item_id);
    cd.add_str("endpoint_id", r.endpoint_id);
    cd.add_int("attempt", r.attempt);
    res.events.push_back(make_event(env, "CallDispatched", cd.finish()));
    res.result_json = serialize_reservation_json(r);
    return res;
}

ApplyResult Engine::handle_settle_call(const CommandEnvelope& env, const SettleCallCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "SettleCall requires internal role.");
    auto rit = reservations_.find(cmd.reservation_id);
    if (rit == reservations_.end()) return reject(env, "UNKNOWN_RESERVATION", "Reservation not found.");
    Reservation& r = rit->second;

    // Duplicate receipt idempotency check (§6.4 rule 4 & T12 & T24)
    if (r.state == ReservationState::SETTLED) {
        if (r.settled_receipt_id == cmd.receipt_id &&
            r.settled_total_input == cmd.total_input &&
            r.settled_cached_input == cmd.cached_input &&
            r.settled_output_tokens == cmd.output_tokens &&
            r.settled_charged_u == cmd.actual_u) {
            ApplyResult res;
            res.accepted = true;
            res.code = "IDEMPOTENT_REPLAY";
            res.result_json = r.settled_result_json.empty() ? serialize_reservation_json(r) : r.settled_result_json;
            return res;
        }
        ApplyResult res;
        res.accepted = false;
        res.code = "RECEIPT_CONFLICT";
        res.message = "Conflicting duplicate receipt for already settled reservation.";
        JsonObj rec;
        rec.add_str("reservation_id", r.reservation_id);
        rec.add_str("existing_receipt_id", r.settled_receipt_id);
        rec.add_str("new_receipt_id", cmd.receipt_id);
        rec.add_str("reason", "RECEIPT_CONFLICT");
        res.events.push_back(make_event(env, "ReconciliationNeeded", rec.finish()));
        return res;
    }

    if (r.state != ReservationState::DISPATCHED) {
        return reject(env, "INVALID_RESERVATION_STATE", "Only DISPATCHED reservations can be settled.");
    }
    if (!cmd.endpoint_id.empty() && cmd.endpoint_id != r.endpoint_id) {
        return reject(env, "RECEIPT_MISMATCH", "Receipt endpoint_id mismatch.");
    }
    if (cmd.attempt != r.attempt) {
        return reject(env, "RECEIPT_MISMATCH", "Receipt attempt mismatch.");
    }
    if (cmd.total_input < 0 || cmd.cached_input < 0 || cmd.output_tokens < 0 || cmd.cached_input > cmd.total_input) {
        return reject(env, "BAD_USAGE", "Invalid token usage (cached > total_input or negative).");
    }

    std::int64_t uncached = cmd.total_input - cmd.cached_input;
    Credits used_ic = 0;
    if (!metered_ic(uncached, cmd.cached_input, cmd.output_tokens, used_ic)) {
        return reject(env, "NUMERIC_OVERFLOW", "Metered IC overflow.");
    }

    LedgerOverlay ov(ledger_);
    std::string err;
    Credits released_ic = 0;
    Credits expired_ic = 0;
    Money charged_u = 0;

    if (r.source == ReservationSource::INTERNAL) {
        if (used_ic > r.reserved_ic) {
            // Keep frozen and emit ReconciliationNeeded (T24!)
            r.state = ReservationState::PENDING_RECONCILIATION;
            ApplyResult res;
            res.accepted = false;
            res.code = "OVER_USAGE_RECONCILE";
            res.message = "Actual metered IC exceeds reserved IC; frozen pending reconciliation.";
            JsonObj rec;
            rec.add_str("reservation_id", r.reservation_id);
            rec.add_str("task_id", r.task_id);
            rec.add_str("receipt_id", cmd.receipt_id);
            rec.add_int("reserved_ic", r.reserved_ic);
            rec.add_int("used_ic", used_ic);
            rec.add_str("reason", "OVER_USAGE");
            res.events.push_back(make_event(env, "ReconciliationNeeded", rec.finish()));
            return res;
        }
        const Instrument& inst = instruments_.at(*r.instrument_id);
        bool inst_expired = (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms);
        if (!ov.settle_ic_call(r.account_id, inst.id, r.reserved_ic, used_ic, inst_expired, r.reservation_id, err)) {
            return reject(env, err, "Internal call settlement failed.");
        }
        Credits rem = r.reserved_ic - used_ic;
        if (inst_expired) expired_ic = rem;
        else released_ic = rem;
    } else {
        if (cmd.actual_u < 0 || cmd.actual_u > r.reserved_u) {
            r.state = ReservationState::PENDING_RECONCILIATION;
            ApplyResult res;
            res.accepted = false;
            res.code = "OVER_USAGE_RECONCILE";
            res.message = "Actual external cost exceeds reserved_u; frozen pending reconciliation.";
            JsonObj rec;
            rec.add_str("reservation_id", r.reservation_id);
            rec.add_str("task_id", r.task_id);
            rec.add_str("receipt_id", cmd.receipt_id);
            rec.add_int("reserved_u", r.reserved_u);
            rec.add_int("actual_u", cmd.actual_u);
            rec.add_str("reason", "OVER_USAGE");
            res.events.push_back(make_event(env, "ReconciliationNeeded", rec.finish()));
            return res;
        }
        if (!ov.settle_cash_call(r.account_id, r.reserved_u, cmd.actual_u, r.reservation_id, err)) {
            return reject(env, err, "External call settlement failed.");
        }
        charged_u = cmd.actual_u;
        used_ic = 0;  // External calls do NOT consume internal IC!
    }

    ov.commit();

    // Update task accounting & completion count
    Task* task_ptr = nullptr;
    if (!r.task_id.empty()) {
        auto tit = tasks_.find(r.task_id);
        if (tit != tasks_.end()) {
            task_ptr = &tit->second;
            if (r.source == ReservationSource::EXTERNAL) {
                task_ptr->committed_u -= r.reserved_u;
                task_ptr->spent_u += charged_u;
            }
            bool late = cmd.is_late || (env.ts_ms >= task_ptr->deadline_ms);
            if (late) task_ptr->late_count += 1;
            else task_ptr->completed_count += 1;
        }
    }

    r.state = ReservationState::SETTLED;
    r.settled_receipt_id = cmd.receipt_id;
    r.settled_total_input = cmd.total_input;
    r.settled_cached_input = cmd.cached_input;
    r.settled_output_tokens = cmd.output_tokens;
    r.settled_used_ic = used_ic;
    r.settled_released_ic = released_ic;
    r.settled_expired_ic = expired_ic;
    r.settled_charged_u = charged_u;

    JsonObj usage;
    usage.add_int("uncached", uncached);
    usage.add_int("cached", cmd.cached_input);
    usage.add_int("output", cmd.output_tokens);
    usage.add_bool("passed", cmd.passed);
    std::string usage_str = usage.finish();

    JsonObj cs;
    cs.add_str("reservation_id", r.reservation_id);
    cs.add_str("receipt_id", cmd.receipt_id);
    cs.add_str("task_id", r.task_id);
    cs.add_str("item_id", r.item_id);
    cs.add_str("source", to_string(r.source));
    cs.add_opt_str("instrument_id", r.instrument_id);
    cs.add_str("endpoint_id", r.endpoint_id);
    cs.add_raw("usage", usage_str);
    cs.add_int("used_ic", used_ic);
    cs.add_int("charged_u", charged_u);
    cs.add_int("released_ic", released_ic);
    cs.add_int("expired_ic", expired_ic);
    std::string cs_str = cs.finish();
    r.settled_result_json = cs_str;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    res.events.push_back(make_event(env, "CallSettled", cs_str));
    if (task_ptr) {
        JsonObj tu;
        tu.add_str("task_id", task_ptr->task_id);
        tu.add_int("plan_version", task_ptr->plan_version);
        tu.add_str("state", to_string(task_ptr->state));
        tu.add_int("completed_count", task_ptr->completed_count);
        tu.add_int("late_count", task_ptr->late_count);
        tu.add_int("spent_u", task_ptr->spent_u);
        tu.add_int("committed_u", task_ptr->committed_u);
        tu.add_str("reason_code", "CALL_SETTLED");
        res.events.push_back(make_event(env, "TaskUpdated", tu.finish()));
    }
    append_ledger_and_balance_events(env, ov, res.events);
    res.result_json = cs_str;
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_fail_call(const CommandEnvelope& env, const FailCallCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "FailCall requires internal role.");
    auto rit = reservations_.find(cmd.reservation_id);
    if (rit == reservations_.end()) return reject(env, "UNKNOWN_RESERVATION", "Reservation not found.");
    Reservation& r = rit->second;

    if (r.state == ReservationState::RELEASED) {
        ApplyResult res;
        res.accepted = true;
        res.code = "IDEMPOTENT_REPLAY";
        res.result_json = serialize_reservation_json(r);
        return res;
    }
    if (r.state == ReservationState::SETTLED) {
        return reject(env, "RESERVATION_TERMINAL", "Reservation already settled.");
    }

    if (cmd.unknown_outcome || !cmd.not_executed) {
        // Unknown outcome -> keep frozen in PENDING_RECONCILIATION (§6.4 rule 3)
        r.state = ReservationState::PENDING_RECONCILIATION;
        ApplyResult res;
        res.accepted = true;
        res.code = "PENDING_RECONCILIATION";
        JsonObj rec;
        rec.add_str("reservation_id", r.reservation_id);
        rec.add_str("task_id", r.task_id);
        rec.add_str("item_id", r.item_id);
        rec.add_str("reason", cmd.reason);
        res.events.push_back(make_event(env, "ReconciliationNeeded", rec.finish()));
        res.result_json = serialize_reservation_json(r);
        return res;
    }

    LedgerOverlay ov(ledger_);
    std::string err;
    Credits released_ic = 0;
    Credits expired_ic = 0;

    if (r.source == ReservationSource::INTERNAL && r.instrument_id.has_value()) {
        const Instrument& inst = instruments_.at(*r.instrument_id);
        bool to_exp = (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms);
        if (!ov.release_ic_call(r.account_id, inst.id, r.reserved_ic, to_exp, cmd.reason, r.reservation_id, err)) {
            return reject(env, err, "Failed releasing IC call reservation.");
        }
        if (to_exp) expired_ic = r.reserved_ic;
        else released_ic = r.reserved_ic;
    } else if (r.source == ReservationSource::EXTERNAL) {
        if (!ov.release_cash_call(r.account_id, r.reserved_u, cmd.reason, r.reservation_id, err)) {
            return reject(env, err, "Failed releasing cash call reservation.");
        }
        if (!r.task_id.empty()) {
            auto tit = tasks_.find(r.task_id);
            if (tit != tasks_.end()) tit->second.committed_u -= r.reserved_u;
        }
    }

    ov.commit();
    r.state = ReservationState::RELEASED;
    r.settled_receipt_id = cmd.receipt_id;
    r.settled_released_ic = released_ic;
    r.settled_expired_ic = expired_ic;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj cr;
    cr.add_str("reservation_id", r.reservation_id);
    cr.add_str("task_id", r.task_id);
    cr.add_str("item_id", r.item_id);
    cr.add_str("reason", cmd.reason);
    cr.add_int("released_ic", released_ic);
    cr.add_int("expired_ic", expired_ic);
    cr.add_int("released_u", r.source == ReservationSource::EXTERNAL ? r.reserved_u : 0);
    res.events.push_back(make_event(env, "CallReleased", cr.finish()));
    append_ledger_and_balance_events(env, ov, res.events);
    res.result_json = serialize_reservation_json(r);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_reconcile_call(const CommandEnvelope& env, const ReconcileCallCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        return reject(env, "FORBIDDEN", "Reconciliation requires operator or internal role.");
    }
    auto rit = reservations_.find(cmd.reservation_id);
    if (rit == reservations_.end()) return reject(env, "UNKNOWN_RESERVATION", "Reservation not found.");
    Reservation& r = rit->second;
    if (r.state != ReservationState::PENDING_RECONCILIATION) {
        return reject(env, "INVALID_RESERVATION_STATE", "Reservation is not PENDING_RECONCILIATION.");
    }

    LedgerOverlay ov(ledger_);
    std::string err;
    Credits used_ic = 0, released_ic = 0, expired_ic = 0;
    Money charged_u = 0;

    if (r.source == ReservationSource::INTERNAL && r.instrument_id.has_value()) {
        if (cmd.used_ic < 0 || cmd.used_ic > r.reserved_ic) {
            return reject(env, "BAD_USAGE", "Reconciled used_ic must be within [0, reserved_ic].");
        }
        const Instrument& inst = instruments_.at(*r.instrument_id);
        bool inst_exp = (inst.status == InstrumentStatus::EXPIRED || env.ts_ms >= inst.expiry_ms);
        if (!ov.settle_ic_call(r.account_id, inst.id, r.reserved_ic, cmd.used_ic, inst_exp, r.reservation_id, err)) {
            return reject(env, err, "Reconciliation IC settlement failed.");
        }
        used_ic = cmd.used_ic;
        Credits rem = r.reserved_ic - used_ic;
        if (inst_exp) expired_ic = rem;
        else released_ic = rem;
    } else {
        if (cmd.actual_u < 0 || cmd.actual_u > r.reserved_u) {
            return reject(env, "BAD_AMOUNT", "Reconciled actual_u must be within [0, reserved_u].");
        }
        if (!ov.settle_cash_call(r.account_id, r.reserved_u, cmd.actual_u, r.reservation_id, err)) {
            return reject(env, err, "Reconciliation cash settlement failed.");
        }
        charged_u = cmd.actual_u;
        if (!r.task_id.empty()) {
            auto tit = tasks_.find(r.task_id);
            if (tit != tasks_.end()) {
                tit->second.committed_u -= r.reserved_u;
                tit->second.spent_u += charged_u;
            }
        }
    }

    ov.commit();
    r.state = ReservationState::SETTLED;
    r.settled_receipt_id = "reconcile:" + env.command_id;
    r.settled_used_ic = used_ic;
    r.settled_released_ic = released_ic;
    r.settled_expired_ic = expired_ic;
    r.settled_charged_u = charged_u;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj cs;
    cs.add_str("reservation_id", r.reservation_id);
    cs.add_str("operator_id", cmd.operator_id);
    cs.add_str("reason", cmd.reason);
    cs.add_int("used_ic", used_ic);
    cs.add_int("charged_u", charged_u);
    cs.add_int("released_ic", released_ic);
    cs.add_int("expired_ic", expired_ic);
    res.events.push_back(make_event(env, "CallSettled", cs.finish()));
    append_ledger_and_balance_events(env, ov, res.events);
    res.result_json = serialize_reservation_json(r);
    verify_post_commit(res);
    return res;
}

ApplyResult Engine::handle_apply_quote(const CommandEnvelope& env, const ApplyQuoteCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        return reject(env, "FORBIDDEN", "ApplyQuote requires internal or operator role.");
    }
    if (!cmd.instrument_id.empty()) {
        auto iit = instruments_.find(cmd.instrument_id);
        if (iit != instruments_.end()) {
            // Note: external quote updates ref_ticks ONLY, NEVER modifies last_trade_ticks or book! (§8.1, §9.1)
            iit->second.ref_ticks = cmd.ref_ticks;
        }
    }
    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj q;
    q.add_str("source", cmd.source);
    q.add_str("instrument_id", cmd.instrument_id);
    q.add_opt_int("ref_ticks", cmd.ref_ticks);
    q.add_str("quote_id", cmd.quote_id);
    q.add_int("effective_ms", cmd.effective_ms > 0 ? cmd.effective_ms : env.ts_ms);
    q.add_raw("details", cmd.payload_json.empty() ? "{}" : cmd.payload_json);
    std::string q_str = q.finish();
    res.events.push_back(make_event(env, "QuoteUpdated", q_str));
    res.result_json = std::move(q_str);
    return res;
}

ApplyResult Engine::handle_apply_shock(const CommandEnvelope& env, const ApplyShockCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        return reject(env, "FORBIDDEN", "ApplyShock requires operator or internal role.");
    }
    if (cmd.shock_id.empty()) return reject(env, "BAD_REQUEST", "shock_id required.");
    ShockRecord sr;
    sr.shock_id = cmd.shock_id;
    sr.kind = cmd.kind;
    sr.target_id = cmd.target_id;
    sr.effective_ms = cmd.effective_ms > 0 ? cmd.effective_ms : env.ts_ms;
    sr.duration_ms = cmd.duration_ms;
    sr.params_json = cmd.params_json.empty() ? "{}" : cmd.params_json;
    sr.active = true;
    sr.start_seq = last_seq_ + 1;
    shocks_[sr.shock_id] = sr;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj p;
    p.add_str("shock_id", sr.shock_id);
    p.add_str("kind", sr.kind);
    p.add_str("target_id", sr.target_id);
    p.add_int("effective_ms", sr.effective_ms);
    p.add_opt_int("duration_ms", sr.duration_ms);
    p.add_raw("params", sr.params_json);
    std::string p_str = p.finish();
    res.events.push_back(make_event(env, "ShockStarted", p_str));
    res.result_json = std::move(p_str);
    return res;
}

ApplyResult Engine::handle_end_shock(const CommandEnvelope& env, const EndShockCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator") {
        return reject(env, "FORBIDDEN", "EndShock requires operator or internal role.");
    }
    auto it = shocks_.find(cmd.shock_id);
    if (it == shocks_.end()) return reject(env, "UNKNOWN_SHOCK", "Shock not found.");
    it->second.active = false;
    it->second.end_seq = last_seq_ + 1;

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj p;
    p.add_str("shock_id", cmd.shock_id);
    p.add_str("kind", it->second.kind);
    p.add_str("target_id", it->second.target_id);
    p.add_int("effective_ms", cmd.effective_ms > 0 ? cmd.effective_ms : env.ts_ms);
    std::string p_str = p.finish();
    res.events.push_back(make_event(env, "ShockEnded", p_str));
    res.result_json = std::move(p_str);
    return res;
}

ApplyResult Engine::handle_record_decision(const CommandEnvelope& env, const RecordDecisionCmd& cmd) {
    if (env.actor_role != "internal") return reject(env, "FORBIDDEN", "RecordDecision requires internal role.");
    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    JsonObj p;
    p.add_str("decision_id", cmd.decision_id);
    p.add_str("strategy_id", cmd.strategy_id);
    p.add_str("account_id", cmd.account_id);
    p.add_int("observed_seq", cmd.observed_seq);
    p.add_str("reason_code", cmd.reason_code);
    p.add_raw("features", cmd.features_json.empty() ? "{}" : cmd.features_json);
    p.add_raw("intent_ids", cmd.intent_ids_json.empty() ? "[]" : cmd.intent_ids_json);
    std::string p_str = p.finish();
    res.events.push_back(make_event(env, "DecisionRecorded", p_str));
    res.result_json = std::move(p_str);
    return res;
}

ApplyResult Engine::handle_set_strategy(const CommandEnvelope& env, const SetStrategyCmd& cmd) {
    if (env.actor_role != "internal" && env.actor_role != "operator" && env.actor_id != cmd.account_id) {
        return reject(env, "FORBIDDEN", "Cannot modify another account's strategy.");
    }
    auto& sr = strategies_[cmd.strategy_id];
    sr.strategy_id = cmd.strategy_id;
    sr.account_id = cmd.account_id;
    sr.enabled = cmd.enabled;
    sr.version += 1;
    sr.params_json = cmd.params_json.empty() ? "{}" : cmd.params_json;

    LedgerOverlay ov(ledger_);
    std::string err;
    std::vector<Order> cancelled_orders;
    std::map<std::tuple<std::string, Side, Tick>, Lots> deltas;

    // Stopping a strategy cancels its open orders by default (§10.2)
    if (!cmd.enabled && cmd.cancel_open_orders && !cmd.account_id.empty()) {
        for (auto& [iid, book] : books_) {
            const Instrument& inst = instruments_.at(iid);
            auto ait = book.account_orders.find(cmd.account_id);
            if (ait == book.account_orders.end()) continue;
            std::vector<std::string> oids(ait->second.begin(), ait->second.end());
            std::sort(oids.begin(), oids.end());
            for (const auto& oid : oids) {
                Order& o = orders_.at(oid);
                if (!o.is_active()) continue;
                Lots rem = o.leaves_lots;
                if (o.side == Side::BUY) {
                    Money rel_u = 0;
                    if (!notional_u(o.price_ticks, rem, inst.tick_size_u, rel_u) ||
                        !ov.release_cash_order(o.account_id, rel_u, "STRATEGY_STOPPED", o.order_id, err)) {
                        return reject(env, err, "Failed releasing order on strategy stop.");
                    }
                    if (o.task_id.has_value()) {
                        auto tit = tasks_.find(*o.task_id);
                        if (tit != tasks_.end()) tit->second.committed_u -= rel_u;
                    }
                } else {
                    Credits rel_ic = 0;
                    if (!safe_mul(rem, inst.lot_ic, rel_ic) ||
                        !ov.release_ic_order(o.account_id, inst.id, rel_ic, "STRATEGY_STOPPED", o.order_id, err)) {
                        return reject(env, err, "Failed releasing IC on strategy stop.");
                    }
                }
                book.remove_order(o);
                deltas[{inst.id, o.side, o.price_ticks}] = book.level_qty(o.side, o.price_ticks);
                o.cancelled_lots += rem;
                o.leaves_lots = 0;
                o.status = OrderStatus::CANCELLED;
                o.last_reason = "STRATEGY_STOPPED";
                cancelled_orders.push_back(o);
            }
        }
    }
    ov.commit();

    ApplyResult res;
    res.accepted = true;
    res.code = "OK";
    for (const auto& o : cancelled_orders) {
        res.events.push_back(make_event(env, "OrderCancelled", serialize_order_update_json(o, "STRATEGY_STOPPED")));
    }
    JsonObj sc;
    sc.add_str("strategy_id", sr.strategy_id);
    sc.add_str("account_id", sr.account_id);
    sc.add_bool("enabled", sr.enabled);
    sc.add_int("version", sr.version);
    sc.add_raw("params", sr.params_json);
    std::string sc_str = sc.finish();
    res.events.push_back(make_event(env, "StrategyChanged", sc_str));
    append_ledger_and_balance_events(env, ov, res.events);
    append_book_delta_events(env, deltas, res.events);
    res.result_json = std::move(sc_str);
    verify_post_commit(res);
    return res;
}

std::optional<std::string> Engine::check_all_invariants() const {
    // 1. Account cash non-negative & total cash conservation
    Money sum_cash = 0;
    for (const auto& [aid, acc] : ledger_.accounts) {
        if (acc.cash_free_u < 0 || acc.cash_order_u < 0 || acc.cash_call_u < 0) {
            return "Negative cash bucket for account " + aid;
        }
        sum_cash += acc.cash_total_u();
    }
    if (sum_cash + ledger_.supplier_paid_u != ledger_.initial_cash_u) {
        return "Cash conservation violated: accounts=" + std::to_string(sum_cash) +
               " supplier_paid=" + std::to_string(ledger_.supplier_paid_u) +
               " initial=" + std::to_string(ledger_.initial_cash_u);
    }

    // 2. Position IC non-negative & per-instrument IC conservation
    std::map<std::string, Credits> sum_ic_by_inst;
    for (const auto& [key, pos] : ledger_.positions) {
        if (pos.free_ic < 0 || pos.order_ic < 0 || pos.call_ic < 0 || pos.used_ic < 0 || pos.expired_ic < 0) {
            return "Negative IC bucket for " + key.first + "/" + key.second;
        }
        sum_ic_by_inst[key.second] += pos.total_ic();
    }
    for (const auto& [iid, issued] : ledger_.issued_ic) {
        Credits got = sum_ic_by_inst[iid];
        if (got != issued) {
            return "IC conservation violated for " + iid + ": got=" + std::to_string(got) +
                   " issued=" + std::to_string(issued);
        }
    }

    // 3. Order invariants & order hold reconciliation
    std::map<std::string, Money> expected_cash_order;
    std::map<std::pair<std::string, std::string>, Credits> expected_ic_order;
    std::map<std::string, Money> expected_task_committed;

    for (const auto& [oid, o] : orders_) {
        if (o.qty_lots != o.filled_lots + o.cancelled_lots + o.leaves_lots) {
            return "Order quantity conservation failed for " + oid;
        }
        if (!o.is_active() && o.leaves_lots != 0) {
            return "Terminal order has non-zero leaves_lots: " + oid;
        }
        if (o.is_active()) {
            const Instrument& inst = instruments_.at(o.instrument_id);
            if (o.side == Side::BUY) {
                Money h = 0;
                notional_u(o.price_ticks, o.leaves_lots, inst.tick_size_u, h);
                expected_cash_order[o.account_id] += h;
                if (o.task_id.has_value()) expected_task_committed[*o.task_id] += h;
            } else {
                expected_ic_order[{o.account_id, o.instrument_id}] += o.leaves_lots * inst.lot_ic;
            }
        }
    }

    // 4. Reservation holds reconciliation
    std::map<std::string, Money> expected_cash_call;
    std::map<std::pair<std::string, std::string>, Credits> expected_ic_call;
    for (const auto& [rid, r] : reservations_) {
        if (r.state == ReservationState::RESERVED || r.state == ReservationState::DISPATCHED ||
            r.state == ReservationState::PENDING_RECONCILIATION) {
            if (r.source == ReservationSource::INTERNAL && r.instrument_id.has_value()) {
                expected_ic_call[{r.account_id, *r.instrument_id}] += r.reserved_ic;
            } else if (r.source == ReservationSource::EXTERNAL) {
                expected_cash_call[r.account_id] += r.reserved_u;
                if (!r.task_id.empty()) expected_task_committed[r.task_id] += r.reserved_u;
            }
        }
    }

    for (const auto& [aid, acc] : ledger_.accounts) {
        if (acc.cash_order_u != expected_cash_order[aid]) {
            return "Account cash_order_u mismatch for " + aid;
        }
        if (acc.cash_call_u != expected_cash_call[aid]) {
            return "Account cash_call_u mismatch for " + aid;
        }
    }
    for (const auto& [key, pos] : ledger_.positions) {
        if (pos.order_ic != expected_ic_order[key]) {
            return "Position order_ic mismatch for " + key.first + "/" + key.second;
        }
        if (pos.call_ic != expected_ic_call[key]) {
            return "Position call_ic mismatch for " + key.first + "/" + key.second;
        }
    }

    // 5. Task budget bounds
    for (const auto& [tid, t] : tasks_) {
        if (t.spent_u < 0 || t.committed_u < 0 || t.spent_u + t.committed_u > t.budget_u) {
            return "Task budget invariant violated for " + tid;
        }
        if (t.committed_u != expected_task_committed[tid]) {
            return "Task committed_u mismatch for " + tid;
        }
    }

    // 6. Book invariants
    for (const auto& [iid, book] : books_) {
        auto err = book.verify_invariants(instruments_.at(iid).phase, orders_);
        if (err.has_value()) return "Book invariant (" + iid + "): " + *err;
    }

    return std::nullopt;
}

std::string Engine::snapshot_json() const {
    JsonObj root;
    root.add_int("version", 1);
    root.add_bool("initialized", initialized_);
    root.add_bool("halted_fatal", halted_fatal_);
    root.add_str("run_id", run_id_);
    root.add_str("market_mode", to_string(market_mode_));
    root.add_int("lot_ic", lot_ic_);
    root.add_int("tick_size_u", tick_size_u_);
    root.add_int("fee_bps", fee_bps_);
    root.add_int("last_seq", last_seq_);
    root.add_int("last_cmd_seq", last_cmd_seq_);
    root.add_int("next_order_num", next_order_num_);
    root.add_int("next_trade_num", next_trade_num_);
    root.add_int("next_posting_id", ledger_.next_posting_id);
    root.add_int("initial_cash_u", ledger_.initial_cash_u);
    root.add_int("supplier_paid_u", ledger_.supplier_paid_u);

    JsonObj rsk;
    rsk.add_int("max_qty_lots", risk_.max_qty_lots);
    rsk.add_int("max_open_orders_per_account", risk_.max_open_orders_per_account);
    rsk.add_int("max_price_ticks", risk_.max_price_ticks);
    rsk.add_int("max_pending_commands", risk_.max_pending_commands);
    rsk.add_int("max_commands_per_second", risk_.max_commands_per_second);
    rsk.add_int("max_reservations_per_account", risk_.max_reservations_per_account);
    root.add_raw("risk", rsk.finish());

    // issued_ic
    JsonObj iic;
    for (const auto& [iid, qty] : ledger_.issued_ic) iic.add_int(iid, qty);
    root.add_raw("issued_ic", iic.finish());

    // instruments
    std::string insts = "[";
    bool first = true;
    for (const auto& [_, inst] : instruments_) {
        if (!first) insts.push_back(',');
        first = false;
        insts.append(serialize_instrument_json(inst));
    }
    insts.push_back(']');
    root.add_raw("instruments", insts);

    // accounts
    std::string accts = "[";
    first = true;
    for (const auto& [_, acc] : ledger_.accounts) {
        if (!first) accts.push_back(',');
        first = false;
        JsonObj aj;
        aj.add_str("account_id", acc.account_id);
        aj.add_str("role", acc.role);
        aj.add_int("cash_free_u", acc.cash_free_u);
        aj.add_int("cash_order_u", acc.cash_order_u);
        aj.add_int("cash_call_u", acc.cash_call_u);
        aj.add_bool("active", acc.active);
        aj.add_int("subscription_cost_u", acc.subscription_cost_u);
        accts.append(aj.finish());
    }
    accts.push_back(']');
    root.add_raw("accounts", accts);

    // positions
    std::string poss = "[";
    first = true;
    for (const auto& [_, pos] : ledger_.positions) {
        if (!first) poss.push_back(',');
        first = false;
        JsonObj pj;
        pj.add_str("account_id", pos.account_id);
        pj.add_str("instrument_id", pos.instrument_id);
        pj.add_int("free_ic", pos.free_ic);
        pj.add_int("order_ic", pos.order_ic);
        pj.add_int("call_ic", pos.call_ic);
        pj.add_int("used_ic", pos.used_ic);
        pj.add_int("expired_ic", pos.expired_ic);
        poss.append(pj.finish());
    }
    poss.push_back(']');
    root.add_raw("positions", poss);

    // orders (sorted by order_id)
    std::string ords = "[";
    first = true;
    for (const auto& [_, o] : orders_) {
        if (!first) ords.push_back(',');
        first = false;
        ords.append(serialize_order_json(o));
    }
    ords.push_back(']');
    root.add_raw("orders", ords);

    // tasks
    std::string tsks = "[";
    first = true;
    for (const auto& [_, t] : tasks_) {
        if (!first) tsks.push_back(',');
        first = false;
        tsks.append(serialize_task_json(t));
    }
    tsks.push_back(']');
    root.add_raw("tasks", tsks);

    // reservations
    std::string ress = "[";
    first = true;
    for (const auto& [_, r] : reservations_) {
        if (!first) ress.push_back(',');
        first = false;
        ress.append(serialize_reservation_json(r));
    }
    ress.push_back(']');
    root.add_raw("reservations", ress);

    return root.finish();
}

std::string Engine::state_digest() const {
    return sha256_hex(snapshot_json());
}

bool Engine::restore_json(const std::string& json_str, std::string& err) {
    JVal root;
    JParser parser(json_str);
    if (!parser.parse(root) || root.type != JVal::OBJ) {
        err = "Invalid snapshot JSON.";
        return false;
    }
    if (root.num("version", 0) != 1) {
        err = "Unsupported snapshot version.";
        return false;
    }

    Engine fresh;
    fresh.initialized_ = root.boolean("initialized", false);
    fresh.halted_fatal_ = root.boolean("halted_fatal", false);
    fresh.run_id_ = root.str("run_id");
    auto mm = parse_market_mode(root.str("market_mode", "HYBRID"));
    if (!mm) { err = "Bad market_mode"; return false; }
    fresh.market_mode_ = *mm;
    fresh.lot_ic_ = root.num("lot_ic", 1000);
    fresh.tick_size_u_ = root.num("tick_size_u", 100);
    fresh.fee_bps_ = root.num("fee_bps", 0);
    fresh.last_seq_ = root.num("last_seq", 0);
    fresh.last_cmd_seq_ = root.num("last_cmd_seq", 0);
    fresh.next_order_num_ = root.num("next_order_num", 1);
    fresh.next_trade_num_ = root.num("next_trade_num", 1);
    fresh.ledger_.next_posting_id = root.num("next_posting_id", 1);
    fresh.ledger_.initial_cash_u = root.num("initial_cash_u", 0);
    fresh.ledger_.supplier_paid_u = root.num("supplier_paid_u", 0);

    if (auto* rsk = root.get("risk"); rsk && rsk->type == JVal::OBJ) {
        fresh.risk_.max_qty_lots = rsk->num("max_qty_lots", 100);
        fresh.risk_.max_open_orders_per_account = rsk->num("max_open_orders_per_account", 64);
        fresh.risk_.max_price_ticks = rsk->num("max_price_ticks", 100000);
        fresh.risk_.max_pending_commands = rsk->num("max_pending_commands", 8192);
        fresh.risk_.max_commands_per_second = rsk->num("max_commands_per_second", 50);
        fresh.risk_.max_reservations_per_account = rsk->num("max_reservations_per_account", 16);
    }

    if (auto* iic = root.get("issued_ic"); iic && iic->type == JVal::OBJ) {
        for (const auto& [k, v] : iic->obj) {
            if (v.type == JVal::INT) fresh.ledger_.issued_ic[k] = v.i;
        }
    }

    if (auto* insts = root.get("instruments"); insts && insts->type == JVal::ARR) {
        for (const auto& item : insts->arr) {
            Instrument inst;
            inst.id = item.str("id");
            inst.model = item.str("model");
            inst.meter_version = item.str("meter_version", "meter-v1");
            inst.service_tier = item.str("service_tier", "STANDARD");
            inst.start_ms = item.num("start_ms");
            inst.expiry_ms = item.num("expiry_ms");
            inst.lot_ic = item.num("lot_ic", 1000);
            inst.tick_size_u = item.num("tick_size_u", 100);
            std::string st = item.str("status", "ACTIVE");
            if (st == "EXPIRED") inst.status = InstrumentStatus::EXPIRED;
            else if (st == "PENDING") inst.status = InstrumentStatus::PENDING;
            else inst.status = InstrumentStatus::ACTIVE;
            auto ph = parse_market_phase(item.str("phase", "CLOB"));
            if (!ph) { err = "Bad phase"; return false; }
            inst.phase = *ph;
            inst.halted = item.boolean("halted", false);
            inst.ref_ticks = item.opt_num("ref_ticks");
            inst.last_trade_ticks = item.opt_num("last_trade_ticks");
            inst.active_auction_id = item.opt_str("active_auction_id");
            inst.auction_anchor_ticks = item.opt_num("auction_anchor_ticks");
            inst.quality_code_bps = item.num("quality_code_bps", 8000);
            fresh.books_[inst.id] = OrderBook{};
            fresh.instruments_[inst.id] = std::move(inst);
        }
    }

    if (auto* accts = root.get("accounts"); accts && accts->type == JVal::ARR) {
        for (const auto& item : accts->arr) {
            Account a;
            a.account_id = item.str("account_id");
            a.role = item.str("role", "trader");
            a.cash_free_u = item.num("cash_free_u");
            a.cash_order_u = item.num("cash_order_u");
            a.cash_call_u = item.num("cash_call_u");
            a.active = item.boolean("active", true);
            a.subscription_cost_u = item.num("subscription_cost_u");
            fresh.ledger_.accounts[a.account_id] = std::move(a);
        }
    }

    if (auto* poss = root.get("positions"); poss && poss->type == JVal::ARR) {
        for (const auto& item : poss->arr) {
            Position p;
            p.account_id = item.str("account_id");
            p.instrument_id = item.str("instrument_id");
            p.free_ic = item.num("free_ic");
            p.order_ic = item.num("order_ic");
            p.call_ic = item.num("call_ic");
            p.used_ic = item.num("used_ic");
            p.expired_ic = item.num("expired_ic");
            fresh.ledger_.positions[{p.account_id, p.instrument_id}] = std::move(p);
        }
    }

    // Restore orders and rebuild book FIFO queues strictly ordered by accepted_seq!
    std::vector<Order> active_to_insert;
    if (auto* ords = root.get("orders"); ords && ords->type == JVal::ARR) {
        for (const auto& item : ords->arr) {
            Order o;
            o.order_id = item.str("order_id");
            o.client_order_id = item.str("client_order_id");
            o.account_id = item.str("account_id");
            o.instrument_id = item.str("instrument_id");
            auto sd = parse_side(item.str("side", "BUY"));
            auto ot = parse_order_type(item.str("type", "LIMIT"));
            auto tf = parse_tif(item.str("tif", "GTC"));
            if (!sd || !ot || !tf) { err = "Bad order enum"; return false; }
            o.side = *sd;
            o.type = *ot;
            o.tif = *tf;
            o.post_only = item.boolean("post_only", false);
            o.price_ticks = item.num("price_ticks");
            o.qty_lots = item.num("qty_lots");
            o.filled_lots = item.num("filled_lots");
            o.cancelled_lots = item.num("cancelled_lots");
            o.leaves_lots = item.num("leaves_lots");
            o.accepted_seq = item.num("accepted_seq");
            o.accepted_ts_ms = item.num("accepted_ts_ms");
            std::string st = item.str("status", "OPEN");
            if (st == "OPEN") o.status = OrderStatus::OPEN;
            else if (st == "PARTIALLY_FILLED") o.status = OrderStatus::PARTIALLY_FILLED;
            else if (st == "FILLED") o.status = OrderStatus::FILLED;
            else if (st == "CANCELLED") o.status = OrderStatus::CANCELLED;
            else o.status = OrderStatus::REJECTED;
            o.last_reason = item.str("last_reason");
            o.task_id = item.opt_str("task_id");
            o.decision_id = item.opt_str("decision_id");
            o.plan_version = item.opt_num("plan_version");
            o.auction_id = item.opt_str("auction_id");
            fresh.client_order_index_[{o.account_id, o.client_order_id}] = o.order_id;
            if (o.is_active()) active_to_insert.push_back(o);
            fresh.orders_[o.order_id] = std::move(o);
        }
    }
    std::sort(active_to_insert.begin(), active_to_insert.end(), [](const Order& a, const Order& b) {
        if (a.accepted_seq != b.accepted_seq) return a.accepted_seq < b.accepted_seq;
        return a.order_id < b.order_id;
    });
    for (const auto& o : active_to_insert) {
        fresh.books_[o.instrument_id].add_order(o);
    }

    if (auto* tsks = root.get("tasks"); tsks && tsks->type == JVal::ARR) {
        for (const auto& item : tsks->arr) {
            Task t;
            t.task_id = item.str("task_id");
            t.client_task_id = item.str("client_task_id");
            t.account_id = item.str("account_id");
            t.kind = item.str("kind");
            t.workload_id = item.str("workload_id");
            t.target_count = item.num("target_count");
            t.completed_count = item.num("completed_count");
            t.late_count = item.num("late_count");
            t.budget_u = item.num("budget_u");
            t.spent_u = item.num("spent_u");
            t.committed_u = item.num("committed_u");
            t.deadline_ms = item.num("deadline_ms");
            t.plan_version = item.num("plan_version", 1);
            auto ts = parse_task_state(item.str("state", "CREATED"));
            if (!ts) { err = "Bad task state"; return false; }
            t.state = *ts;
            t.policy = item.str("policy", "DEADLINE");
            t.quality_min_bps = item.num("quality_min_bps", 7800);
            t.allow_external = item.boolean("allow_external", false);
            t.allow_switch = item.boolean("allow_switch", false);
            t.max_parallel = item.num("max_parallel", 2);
            t.max_child_lots = item.num("max_child_lots", 5);
            t.slippage_bps = item.num("slippage_bps", 200);
            t.max_price_ticks = item.opt_num("max_price_ticks");
            t.auto_sell_surplus = item.boolean("auto_sell_surplus", false);
            t.last_reason = item.str("last_reason");
            if (auto* ai = item.get("allowed_instruments"); ai && ai->type == JVal::ARR) {
                for (const auto& x : ai->arr) if (x.type == JVal::STR) t.allowed_instruments.push_back(x.s);
            }
            if (auto* ae = item.get("allowed_external_models"); ae && ae->type == JVal::ARR) {
                for (const auto& x : ae->arr) if (x.type == JVal::STR) t.allowed_external_models.push_back(x.s);
            }
            fresh.tasks_[t.task_id] = std::move(t);
        }
    }

    if (auto* ress = root.get("reservations"); ress && ress->type == JVal::ARR) {
        for (const auto& item : ress->arr) {
            Reservation r;
            r.reservation_id = item.str("reservation_id");
            r.account_id = item.str("account_id");
            r.task_id = item.str("task_id");
            r.item_id = item.str("item_id");
            r.attempt = item.num("attempt", 1);
            auto src = parse_reservation_source(item.str("source", "INTERNAL"));
            if (!src) { err = "Bad reservation source"; return false; }
            r.source = *src;
            r.instrument_id = item.opt_str("instrument_id");
            r.endpoint_id = item.str("endpoint_id");
            r.quote_id = item.str("quote_id");
            r.reserved_ic = item.num("reserved_ic");
            r.reserved_u = item.num("reserved_u");
            r.input_upper = item.num("input_upper");
            r.output_cap = item.num("output_cap");
            r.expires_at_ms = item.num("expires_at_ms");
            std::string st = item.str("state", "RESERVED");
            if (st == "RESERVED") r.state = ReservationState::RESERVED;
            else if (st == "DISPATCHED") r.state = ReservationState::DISPATCHED;
            else if (st == "SETTLED") r.state = ReservationState::SETTLED;
            else if (st == "RELEASED") r.state = ReservationState::RELEASED;
            else r.state = ReservationState::PENDING_RECONCILIATION;
            r.settled_receipt_id = item.str("settled_receipt_id");
            r.settled_total_input = item.num("settled_total_input");
            r.settled_cached_input = item.num("settled_cached_input");
            r.settled_output_tokens = item.num("settled_output_tokens");
            r.settled_used_ic = item.num("settled_used_ic");
            r.settled_released_ic = item.num("settled_released_ic");
            r.settled_expired_ic = item.num("settled_expired_ic");
            r.settled_charged_u = item.num("settled_charged_u");
            fresh.reservations_[r.reservation_id] = std::move(r);
        }
    }

    auto inv = fresh.check_all_invariants();
    if (inv.has_value()) {
        err = "Restored snapshot failed invariants: " + *inv;
        return false;
    }

    *this = std::move(fresh);
    return true;
}

std::string Engine::book_snapshot_json(const std::string& instrument_id, std::size_t depth) const {
    auto iit = instruments_.find(instrument_id);
    auto bit = books_.find(instrument_id);
    if (iit == instruments_.end() || bit == books_.end()) return "{}";
    const Instrument& inst = iit->second;
    const OrderBook& book = bit->second;

    JsonObj j;
    j.add_str("instrument_id", instrument_id);
    j.add_str("phase", to_string(inst.phase));
    j.add_int("last_seq", last_seq_);
    j.add_opt_int("ref_ticks", inst.ref_ticks);
    j.add_opt_int("last_trade_ticks", inst.last_trade_ticks);

    auto bids = book.top_bids(depth);
    std::string ba = "[";
    for (std::size_t i = 0; i < bids.size(); ++i) {
        if (i) ba.push_back(',');
        JsonObj l;
        l.add_int("price_ticks", bids[i].price_ticks);
        l.add_int("qty_lots", bids[i].qty_lots);
        ba.append(l.finish());
    }
    ba.push_back(']');
    j.add_raw("bids", ba);

    auto asks = book.top_asks(depth);
    std::string aa = "[";
    for (std::size_t i = 0; i < asks.size(); ++i) {
        if (i) aa.push_back(',');
        JsonObj l;
        l.add_int("price_ticks", asks[i].price_ticks);
        l.add_int("qty_lots", asks[i].qty_lots);
        aa.append(l.finish());
    }
    aa.push_back(']');
    j.add_raw("asks", aa);

    if (inst.phase == MarketPhase::FBA) {
        Tick anchor = inst.auction_anchor_ticks.value_or(
            inst.last_trade_ticks.value_or(inst.ref_ticks.value_or(100)));
        auto ind = compute_indicative_fba(book, anchor);
        JsonObj ij;
        ij.add_opt_int("px_ticks", ind.px_ticks);
        ij.add_int("qty_lots", ind.qty_lots);
        ij.add_int("imbalance_lots", ind.imbalance_lots);
        ij.add_int("total_buy_lots", ind.total_buy_lots);
        ij.add_int("total_sell_lots", ind.total_sell_lots);
        ij.add_int("anchor_ticks", ind.anchor_ticks);
        j.add_raw("indicative", ij.finish());
    } else {
        j.add_null("indicative");
    }
    return j.finish();
}

std::string Engine::account_balances_json(const std::string& account_id) const {
    const Account* acc = ledger_.find_account(account_id);
    if (!acc) return "{}";
    JsonObj j;
    j.add_str("account_id", acc->account_id);
    j.add_str("role", acc->role);
    j.add_bool("active", acc->active);
    j.add_int("cash_free_u", acc->cash_free_u);
    j.add_int("cash_order_u", acc->cash_order_u);
    j.add_int("cash_call_u", acc->cash_call_u);
    j.add_int("cash_total_u", acc->cash_total_u());
    j.add_int("subscription_cost_u", acc->subscription_cost_u);

    JsonObj pos_map;
    for (const auto& [iid, _] : instruments_) {
        const Position* p = ledger_.find_position(account_id, iid);
        JsonObj pj;
        pj.add_str("instrument_id", iid);
        pj.add_int("free_ic", p ? p->free_ic : 0);
        pj.add_int("order_ic", p ? p->order_ic : 0);
        pj.add_int("call_ic", p ? p->call_ic : 0);
        pj.add_int("used_ic", p ? p->used_ic : 0);
        pj.add_int("expired_ic", p ? p->expired_ic : 0);
        pos_map.add_raw(iid, pj.finish());
    }
    j.add_raw("positions", pos_map.finish());
    return j.finish();
}

std::string Engine::all_accounts_json() const {
    JsonObj j;
    for (const auto& [aid, _] : ledger_.accounts) {
        j.add_raw(aid, account_balances_json(aid));
    }
    return j.finish();
}

std::string Engine::instruments_json() const {
    std::string arr = "[";
    bool first = true;
    for (const auto& [_, inst] : instruments_) {
        if (!first) arr.push_back(',');
        first = false;
        arr.append(serialize_instrument_json(inst));
    }
    arr.push_back(']');
    return arr;
}

std::string Engine::order_json(const std::string& order_id) const {
    auto it = orders_.find(order_id);
    return it == orders_.end() ? "{}" : serialize_order_json(it->second);
}

std::string Engine::task_json(const std::string& task_id) const {
    auto it = tasks_.find(task_id);
    return it == tasks_.end() ? "{}" : serialize_task_json(it->second);
}

std::string Engine::reservation_json(const std::string& reservation_id) const {
    auto it = reservations_.find(reservation_id);
    return it == reservations_.end() ? "{}" : serialize_reservation_json(it->second);
}

std::string Engine::audit_summary_json() const {
    auto inv = check_all_invariants();
    Money total_cash = 0, total_frozen_u = 0;
    for (const auto& [_, acc] : ledger_.accounts) {
        total_cash += acc.cash_total_u();
        total_frozen_u += acc.cash_order_u + acc.cash_call_u;
    }

    Credits total_frozen_ic = 0;
    std::map<std::string, Credits> used_by_inst, exp_by_inst, free_by_inst, call_by_inst, order_by_inst;
    for (const auto& [key, pos] : ledger_.positions) {
        total_frozen_ic += pos.order_ic + pos.call_ic;
        free_by_inst[key.second] += pos.free_ic;
        order_by_inst[key.second] += pos.order_ic;
        call_by_inst[key.second] += pos.call_ic;
        used_by_inst[key.second] += pos.used_ic;
        exp_by_inst[key.second] += pos.expired_ic;
    }

    std::int64_t open_orders = 0;
    for (const auto& [_, b] : books_) open_orders += static_cast<std::int64_t>(b.active_index.size());

    std::vector<std::string> pending_reconcile;
    std::int64_t inflight_calls = 0;
    for (const auto& [rid, r] : reservations_) {
        if (r.state == ReservationState::PENDING_RECONCILIATION) pending_reconcile.push_back(rid);
        if (r.state == ReservationState::RESERVED || r.state == ReservationState::DISPATCHED) inflight_calls++;
    }

    JsonObj j;
    j.add_bool("ok", !inv.has_value());
    j.add_opt_str("error", inv);
    j.add_str("state_digest", state_digest());
    j.add_int("last_cmd_seq", last_cmd_seq_);
    j.add_int("last_seq", last_seq_);
    j.add_int("initial_cash_u", ledger_.initial_cash_u);
    j.add_int("accounts_cash_u", total_cash);
    j.add_int("supplier_paid_u", ledger_.supplier_paid_u);
    j.add_int("total_frozen_u", total_frozen_u);
    j.add_int("total_frozen_ic", total_frozen_ic);
    j.add_int("open_orders", open_orders);
    j.add_int("inflight_calls", inflight_calls);

    JsonObj inst_sum;
    for (const auto& [iid, issued] : ledger_.issued_ic) {
        JsonObj is;
        is.add_int("issued_ic", issued);
        is.add_int("free_ic", free_by_inst[iid]);
        is.add_int("order_ic", order_by_inst[iid]);
        is.add_int("call_ic", call_by_inst[iid]);
        is.add_int("used_ic", used_by_inst[iid]);
        is.add_int("expired_ic", exp_by_inst[iid]);
        inst_sum.add_raw(iid, is.finish());
    }
    j.add_raw("instruments", inst_sum.finish());

    std::string pr = "[";
    for (std::size_t i = 0; i < pending_reconcile.size(); ++i) {
        if (i) pr.push_back(',');
        pr.append(json_str(pending_reconcile[i]));
    }
    pr.push_back(']');
    j.add_raw("pending_reconciliation", pr);
    return j.finish();
}

}  // namespace tokenx
