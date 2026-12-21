#pragma once

#include <list>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>
#include "tokenx/types.hpp"

namespace tokenx {

struct Order {
    std::string order_id;
    std::string client_order_id;
    std::string account_id;
    std::string instrument_id;
    Side side = Side::BUY;
    OrderType type = OrderType::LIMIT;
    TimeInForce tif = TimeInForce::GTC;
    bool post_only = false;
    Tick price_ticks = 0;
    Lots qty_lots = 0;
    Lots filled_lots = 0;
    Lots cancelled_lots = 0;
    Lots leaves_lots = 0;
    Seq accepted_seq = 0;
    TsMs accepted_ts_ms = 0;
    OrderStatus status = OrderStatus::OPEN;
    std::string last_reason;
    std::optional<std::string> task_id;
    std::optional<std::string> decision_id;
    std::optional<std::int64_t> plan_version;
    std::optional<std::string> auction_id;

    bool is_active() const {
        return status == OrderStatus::OPEN || status == OrderStatus::PARTIALLY_FILLED;
    }
};

struct BookLevel {
    Lots total_lots = 0;
    std::list<std::string> queue;  // FIFO order_ids
};

struct DepthLevel {
    Tick price_ticks = 0;
    Lots qty_lots = 0;
};

struct BookDeltaItem {
    std::string instrument_id;
    Side side = Side::BUY;
    Tick price_ticks = 0;
    Lots remaining_lots = 0;
};

struct IndicativeAuction {
    std::optional<Tick> px_ticks;
    Lots qty_lots = 0;
    Lots imbalance_lots = 0;
    Lots total_buy_lots = 0;
    Lots total_sell_lots = 0;
    Tick anchor_ticks = 0;
};

class OrderBook {
public:
    std::map<Tick, BookLevel, std::greater<Tick>> bids;
    std::map<Tick, BookLevel, std::less<Tick>> asks;

    struct ActiveEntry {
        Side side = Side::BUY;
        Tick price_ticks = 0;
        std::list<std::string>::iterator queue_it;
    };

    std::unordered_map<std::string, ActiveEntry> active_index;
    std::unordered_map<std::string, std::set<std::string>> account_orders;
    std::unordered_map<std::string, std::set<std::string>> task_orders;

    void add_order(const Order& order);
    void reduce_order_qty(const std::string& order_id, Lots delta_lots);
    void remove_order(const Order& order);
    bool has_active(const std::string& order_id) const;
    Lots level_qty(Side side, Tick price) const;

    std::optional<Tick> best_bid() const;
    std::optional<Tick> best_ask() const;

    std::vector<DepthLevel> top_bids(std::size_t depth) const;
    std::vector<DepthLevel> top_asks(std::size_t depth) const;

    // Checks if an account already has an active order on the opposite side (for FBA rule)
    bool has_active_on_side(const std::string& account_id, Side side,
                            const std::map<std::string, Order>& orders) const;

    std::vector<std::string> active_order_ids_sorted_by_seq(const std::map<std::string, Order>& orders) const;
    std::vector<std::string> active_order_ids_for_task(const std::string& task_id,
                                                       const std::map<std::string, Order>& orders) const;

    void clear_all();
    std::optional<std::string> verify_invariants(MarketPhase phase,
                                                 const std::map<std::string, Order>& orders) const;
};

}  // namespace tokenx
