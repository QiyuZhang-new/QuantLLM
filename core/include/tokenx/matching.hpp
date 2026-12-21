#pragma once

#include <map>
#include <optional>
#include <string>
#include <vector>
#include "tokenx/book.hpp"
#include "tokenx/commands.hpp"
#include "tokenx/events.hpp"
#include "tokenx/ledger.hpp"
#include "tokenx/task.hpp"
#include "tokenx/types.hpp"

namespace tokenx {

struct FbaAllocation {
    std::string order_id;
    Lots fill_lots = 0;
    Lots cancel_lots = 0;
};

struct FbaPlan {
    std::optional<Tick> clearing_px;
    Lots clearing_qty = 0;
    Lots imbalance_lots = 0;
    Tick anchor_ticks = 0;
    std::vector<FbaAllocation> buy_allocs;
    std::vector<FbaAllocation> sell_allocs;
};

// Pure read-only indicative auction calculation for FBA UI / clearing
IndicativeAuction compute_indicative_fba(const OrderBook& book, Tick anchor_ticks);

// Full deterministic clearing price + pro-rata largest-remainder allocation
FbaPlan compute_fba_plan(const OrderBook& book, const std::map<std::string, Order>& orders, Tick anchor_ticks);

}  // namespace tokenx
