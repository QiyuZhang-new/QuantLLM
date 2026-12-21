#include "tokenx/book.hpp"

#include <algorithm>
#include <sstream>

namespace tokenx {

void OrderBook::add_order(const Order& order) {
    if (order.leaves_lots <= 0) return;
    if (order.side == Side::BUY) {
        auto& lvl = bids[order.price_ticks];
        lvl.total_lots += order.leaves_lots;
        lvl.queue.push_back(order.order_id);
        auto it = std::prev(lvl.queue.end());
        active_index[order.order_id] = ActiveEntry{Side::BUY, order.price_ticks, it};
    } else {
        auto& lvl = asks[order.price_ticks];
        lvl.total_lots += order.leaves_lots;
        lvl.queue.push_back(order.order_id);
        auto it = std::prev(lvl.queue.end());
        active_index[order.order_id] = ActiveEntry{Side::SELL, order.price_ticks, it};
    }
    account_orders[order.account_id].insert(order.order_id);
    if (order.task_id.has_value()) {
        task_orders[*order.task_id].insert(order.order_id);
    }
}

void OrderBook::reduce_order_qty(const std::string& order_id, Lots delta_lots) {
    auto it = active_index.find(order_id);
    if (it == active_index.end()) return;
    if (it->second.side == Side::BUY) {
        auto lit = bids.find(it->second.price_ticks);
        if (lit != bids.end()) lit->second.total_lots -= delta_lots;
    } else {
        auto lit = asks.find(it->second.price_ticks);
        if (lit != asks.end()) lit->second.total_lots -= delta_lots;
    }
}

void OrderBook::remove_order(const Order& order) {
    auto it = active_index.find(order.order_id);
    if (it == active_index.end()) return;
    const auto entry = it->second;
    if (entry.side == Side::BUY) {
        auto lit = bids.find(entry.price_ticks);
        if (lit != bids.end()) {
            lit->second.total_lots -= order.leaves_lots;
            lit->second.queue.erase(entry.queue_it);
            if (lit->second.queue.empty()) {
                bids.erase(lit);
            }
        }
    } else {
        auto lit = asks.find(entry.price_ticks);
        if (lit != asks.end()) {
            lit->second.total_lots -= order.leaves_lots;
            lit->second.queue.erase(entry.queue_it);
            if (lit->second.queue.empty()) {
                asks.erase(lit);
            }
        }
    }
    active_index.erase(it);
    auto ait = account_orders.find(order.account_id);
    if (ait != account_orders.end()) {
        ait->second.erase(order.order_id);
        if (ait->second.empty()) account_orders.erase(ait);
    }
    if (order.task_id.has_value()) {
        auto tit = task_orders.find(*order.task_id);
        if (tit != task_orders.end()) {
            tit->second.erase(order.order_id);
            if (tit->second.empty()) task_orders.erase(tit);
        }
    }
}

bool OrderBook::has_active(const std::string& order_id) const {
    return active_index.find(order_id) != active_index.end();
}

Lots OrderBook::level_qty(Side side, Tick price) const {
    if (side == Side::BUY) {
        auto it = bids.find(price);
        return it == bids.end() ? 0 : it->second.total_lots;
    }
    auto it = asks.find(price);
    return it == asks.end() ? 0 : it->second.total_lots;
}

std::optional<Tick> OrderBook::best_bid() const {
    if (bids.empty()) return std::nullopt;
    return bids.begin()->first;
}

std::optional<Tick> OrderBook::best_ask() const {
    if (asks.empty()) return std::nullopt;
    return asks.begin()->first;
}

std::vector<DepthLevel> OrderBook::top_bids(std::size_t depth) const {
    std::vector<DepthLevel> out;
    out.reserve(std::min(depth, bids.size()));
    for (const auto& [px, lvl] : bids) {
        if (out.size() >= depth) break;
        out.push_back(DepthLevel{px, lvl.total_lots});
    }
    return out;
}

std::vector<DepthLevel> OrderBook::top_asks(std::size_t depth) const {
    std::vector<DepthLevel> out;
    out.reserve(std::min(depth, asks.size()));
    for (const auto& [px, lvl] : asks) {
        if (out.size() >= depth) break;
        out.push_back(DepthLevel{px, lvl.total_lots});
    }
    return out;
}

bool OrderBook::has_active_on_side(const std::string& account_id, Side side,
                                   const std::map<std::string, Order>& orders) const {
    auto it = account_orders.find(account_id);
    if (it == account_orders.end()) return false;
    for (const auto& oid : it->second) {
        auto oit = orders.find(oid);
        if (oit != orders.end() && oit->second.side == side && oit->second.is_active()) {
            return true;
        }
    }
    return false;
}

std::vector<std::string> OrderBook::active_order_ids_sorted_by_seq(const std::map<std::string, Order>& orders) const {
    std::vector<std::pair<Seq, std::string>> tmp;
    tmp.reserve(active_index.size());
    for (const auto& [oid, _] : active_index) {
        auto oit = orders.find(oid);
        if (oit != orders.end()) {
            tmp.emplace_back(oit->second.accepted_seq, oid);
        }
    }
    std::sort(tmp.begin(), tmp.end());
    std::vector<std::string> res;
    res.reserve(tmp.size());
    for (auto& [_, oid] : tmp) res.push_back(std::move(oid));
    return res;
}

std::vector<std::string> OrderBook::active_order_ids_for_task(const std::string& task_id,
                                                              const std::map<std::string, Order>& orders) const {
    auto it = task_orders.find(task_id);
    if (it == task_orders.end()) return {};
    std::vector<std::pair<Seq, std::string>> tmp;
    tmp.reserve(it->second.size());
    for (const auto& oid : it->second) {
        auto oit = orders.find(oid);
        if (oit != orders.end()) {
            tmp.emplace_back(oit->second.accepted_seq, oid);
        }
    }
    std::sort(tmp.begin(), tmp.end());
    std::vector<std::string> res;
    res.reserve(tmp.size());
    for (auto& [_, oid] : tmp) res.push_back(std::move(oid));
    return res;
}

void OrderBook::clear_all() {
    bids.clear();
    asks.clear();
    active_index.clear();
    account_orders.clear();
    task_orders.clear();
}

std::optional<std::string> OrderBook::verify_invariants(MarketPhase phase,
                                                        const std::map<std::string, Order>& orders) const {
    std::size_t counted = 0;
    for (const auto& [px, lvl] : bids) {
        if (lvl.queue.empty() || lvl.total_lots <= 0) {
            return "Empty or non-positive bid level at px=" + std::to_string(px);
        }
        Lots sum = 0;
        for (const auto& oid : lvl.queue) {
            auto oit = orders.find(oid);
            if (oit == orders.end() || !oit->second.is_active() || oit->second.leaves_lots <= 0 ||
                oit->second.side != Side::BUY || oit->second.price_ticks != px) {
                return "Corrupt bid queue entry: " + oid;
            }
            if (active_index.find(oid) == active_index.end()) {
                return "Missing active_index for bid: " + oid;
            }
            sum += oit->second.leaves_lots;
            counted++;
        }
        if (sum != lvl.total_lots) {
            return "Bid level total_lots mismatch at px=" + std::to_string(px);
        }
    }
    for (const auto& [px, lvl] : asks) {
        if (lvl.queue.empty() || lvl.total_lots <= 0) {
            return "Empty or non-positive ask level at px=" + std::to_string(px);
        }
        Lots sum = 0;
        for (const auto& oid : lvl.queue) {
            auto oit = orders.find(oid);
            if (oit == orders.end() || !oit->second.is_active() || oit->second.leaves_lots <= 0 ||
                oit->second.side != Side::SELL || oit->second.price_ticks != px) {
                return "Corrupt ask queue entry: " + oid;
            }
            if (active_index.find(oid) == active_index.end()) {
                return "Missing active_index for ask: " + oid;
            }
            sum += oit->second.leaves_lots;
            counted++;
        }
        if (sum != lvl.total_lots) {
            return "Ask level total_lots mismatch at px=" + std::to_string(px);
        }
    }
    if (counted != active_index.size()) {
        return "active_index count mismatch";
    }
    if (phase == MarketPhase::CLOB && !bids.empty() && !asks.empty()) {
        if (bids.begin()->first >= asks.begin()->first) {
            return "Crossed CLOB book: best_bid=" + std::to_string(bids.begin()->first) +
                   " >= best_ask=" + std::to_string(asks.begin()->first);
        }
    }
    if (phase == MarketPhase::EXPIRED && !active_index.empty()) {
        return "Expired instrument still has active orders";
    }
    return std::nullopt;
}

}  // namespace tokenx
