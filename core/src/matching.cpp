#include "tokenx/matching.hpp"

#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <set>
#include <tuple>

namespace tokenx {

namespace {

struct ClearingPick {
    bool has_trade = false;
    Tick px = 0;
    Lots volume = 0;
    Lots imbalance = 0;
    Lots total_buy = 0;
    Lots total_sell = 0;
};

// Linear scan over merged ascending distinct limit prices per §5.3
ClearingPick pick_clearing_price(const OrderBook& book, Tick anchor_ticks) {
    ClearingPick pick;

    // Collect distinct candidate prices in ascending order
    std::set<Tick> prices;
    Lots total_buy = 0;
    Lots total_sell = 0;
    for (const auto& [px, lvl] : book.bids) {
        prices.insert(px);
        total_buy += lvl.total_lots;
    }
    for (const auto& [px, lvl] : book.asks) {
        prices.insert(px);
        total_sell += lvl.total_lots;
    }
    pick.total_buy = total_buy;
    pick.total_sell = total_sell;

    if (prices.empty() || total_buy == 0 || total_sell == 0) {
        return pick;
    }

    // Initial D = total_buy (all bids >= min price), S = 0.
    // As we sweep ascending p: first add sell volume at p, evaluate key(p), then subtract buy volume at p.
    Lots D = total_buy;
    Lots S = 0;
    bool best_set = false;
    std::tuple<Lots, Lots, Tick, Tick> best_key;

    for (Tick p : prices) {
        auto ait = book.asks.find(p);
        if (ait != book.asks.end()) {
            S += ait->second.total_lots;
        }
        Lots V = std::min(D, S);
        Lots I = (D >= S) ? (D - S) : (S - D);
        if (V > 0) {
            Tick dist = (p >= anchor_ticks) ? (p - anchor_ticks) : (anchor_ticks - p);
            auto key = std::make_tuple(-V, I, dist, p);
            if (!best_set || key < best_key) {
                best_set = true;
                best_key = key;
                pick.has_trade = true;
                pick.px = p;
                pick.volume = V;
                pick.imbalance = I;
            }
        }
        auto bit = book.bids.find(p);
        if (bit != book.bids.end()) {
            D -= bit->second.total_lots;
        }
    }

    return pick;
}

// Pro-rata allocation at marginal level using largest-remainder + accepted_seq tie-break (§5.3)
std::vector<FbaAllocation> allocate_side(
    const std::vector<std::pair<Tick, std::vector<const Order*>>>& ordered_levels,
    Lots target_volume) {
    std::vector<FbaAllocation> result;
    Lots remaining = target_volume;

    for (const auto& [px, level_orders] : ordered_levels) {
        (void)px;
        // Sort orders within level by accepted_seq ASC (deterministic FIFO)
        std::vector<const Order*> sorted = level_orders;
        std::sort(sorted.begin(), sorted.end(), [](const Order* a, const Order* b) {
            if (a->accepted_seq != b->accepted_seq) return a->accepted_seq < b->accepted_seq;
            return a->order_id < b->order_id;
        });

        Lots level_total = 0;
        for (const Order* o : sorted) level_total += o->leaves_lots;

        if (remaining <= 0) {
            for (const Order* o : sorted) {
                result.push_back(FbaAllocation{o->order_id, 0, o->leaves_lots});
            }
            continue;
        }

        if (remaining >= level_total) {
            for (const Order* o : sorted) {
                result.push_back(FbaAllocation{o->order_id, o->leaves_lots, 0});
            }
            remaining -= level_total;
            continue;
        }

        // Marginal level: allocate `remaining` out of `level_total`
        struct Share {
            std::size_t idx;
            Lots base;
            __int128 rem;
            Seq accepted_seq;
            std::string order_id;
        };
        std::vector<Share> shares;
        shares.reserve(sorted.size());
        Lots assigned_sum = 0;
        for (std::size_t i = 0; i < sorted.size(); ++i) {
            __int128 num = static_cast<__int128>(remaining) * static_cast<__int128>(sorted[i]->leaves_lots);
            Lots base = static_cast<Lots>(num / level_total);
            __int128 rem = num % level_total;
            assigned_sum += base;
            shares.push_back(Share{i, base, rem, sorted[i]->accepted_seq, sorted[i]->order_id});
        }

        Lots leftover = remaining - assigned_sum;
        std::vector<std::size_t> order_idx(shares.size());
        for (std::size_t i = 0; i < shares.size(); ++i) order_idx[i] = i;
        std::sort(order_idx.begin(), order_idx.end(), [&](std::size_t a, std::size_t b) {
            if (shares[a].rem != shares[b].rem) return shares[a].rem > shares[b].rem;
            if (shares[a].accepted_seq != shares[b].accepted_seq) return shares[a].accepted_seq < shares[b].accepted_seq;
            return shares[a].order_id < shares[b].order_id;
        });
        for (Lots k = 0; k < leftover && static_cast<std::size_t>(k) < order_idx.size(); ++k) {
            shares[order_idx[static_cast<std::size_t>(k)]].base += 1;
        }

        // Emit in deterministic (accepted_seq ASC) order for pairing!
        for (std::size_t i = 0; i < sorted.size(); ++i) {
            Lots fill = shares[i].base;
            Lots cancel = sorted[i]->leaves_lots - fill;
            result.push_back(FbaAllocation{sorted[i]->order_id, fill, cancel});
        }
        remaining = 0;
    }

    return result;
}

}  // namespace

IndicativeAuction compute_indicative_fba(const OrderBook& book, Tick anchor_ticks) {
    IndicativeAuction out;
    out.anchor_ticks = anchor_ticks;
    ClearingPick pick = pick_clearing_price(book, anchor_ticks);
    out.total_buy_lots = pick.total_buy;
    out.total_sell_lots = pick.total_sell;
    if (pick.has_trade) {
        out.px_ticks = pick.px;
        out.qty_lots = pick.volume;
        out.imbalance_lots = pick.imbalance;
    } else {
        out.px_ticks = std::nullopt;
        out.qty_lots = 0;
        out.imbalance_lots = (pick.total_buy >= pick.total_sell)
                                 ? (pick.total_buy - pick.total_sell)
                                 : (pick.total_sell - pick.total_buy);
    }
    return out;
}

FbaPlan compute_fba_plan(const OrderBook& book, const std::map<std::string, Order>& orders, Tick anchor_ticks) {
    FbaPlan plan;
    plan.anchor_ticks = anchor_ticks;
    ClearingPick pick = pick_clearing_price(book, anchor_ticks);
    if (!pick.has_trade) {
        plan.clearing_px = std::nullopt;
        plan.clearing_qty = 0;
        plan.imbalance_lots = (pick.total_buy >= pick.total_sell)
                                  ? (pick.total_buy - pick.total_sell)
                                  : (pick.total_sell - pick.total_buy);
        // All orders cancel
        for (const auto& [px, lvl] : book.bids) {
            for (const auto& oid : lvl.queue) {
                const auto& o = orders.at(oid);
                plan.buy_allocs.push_back(FbaAllocation{oid, 0, o.leaves_lots});
            }
        }
        for (const auto& [px, lvl] : book.asks) {
            for (const auto& oid : lvl.queue) {
                const auto& o = orders.at(oid);
                plan.sell_allocs.push_back(FbaAllocation{oid, 0, o.leaves_lots});
            }
        }
        return plan;
    }

    plan.clearing_px = pick.px;
    plan.clearing_qty = pick.volume;
    plan.imbalance_lots = pick.imbalance;

    // Bids ordered DESC
    std::vector<std::pair<Tick, std::vector<const Order*>>> bid_levels;
    for (const auto& [px, lvl] : book.bids) {
        std::vector<const Order*> vec;
        vec.reserve(lvl.queue.size());
        for (const auto& oid : lvl.queue) vec.push_back(&orders.at(oid));
        bid_levels.emplace_back(px, std::move(vec));
    }

    // Asks ordered ASC
    std::vector<std::pair<Tick, std::vector<const Order*>>> ask_levels;
    for (const auto& [px, lvl] : book.asks) {
        std::vector<const Order*> vec;
        vec.reserve(lvl.queue.size());
        for (const auto& oid : lvl.queue) vec.push_back(&orders.at(oid));
        ask_levels.emplace_back(px, std::move(vec));
    }

    plan.buy_allocs = allocate_side(bid_levels, pick.volume);
    plan.sell_allocs = allocate_side(ask_levels, pick.volume);
    return plan;
}

}  // namespace tokenx
