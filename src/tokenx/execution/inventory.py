"""Value one resale now and at most one future reservation on a fixed contract."""
from fractions import Fraction

BPS = 10_000


def inventory_plans(*, book, free_ic, cash_free_u, paid_u, required_ic, p_bps, safety_ic,
                    min_price_ticks, max_price_ticks, budget_u, lot_ic, tick_size_u, max_lots,
                    plan_purchase, market_error=None, future_error=None):
    """Pure calculation. The planner only sees the supplied book and hypothetical balances."""
    bids = [b for b in book["bids"] if b["price_ticks"] >= min_price_ticks]
    available = max(0, free_ic - safety_ic) // lot_ic
    depth = sum(b["qty_lots"] for b in bids)
    limit = min(available, depth, max_lots)
    block = market_error
    if not block and free_ic < lot_ic:
        block = "NO_WHOLE_LOT"
    elif not block and not available:
        block = "SAFETY_STOCK"
    elif not block and not depth:
        own = book.get("own_bid_ticks")
        if own is not None and own >= min_price_ticks:
            block = "SELF_TRADE"
        elif book["bids"] or own is not None:
            block = "SELL_PRICE_LIMIT"
        else:
            block = "NO_BIDS"

    rows = []
    proceeds = 0
    levels = []
    level_index = 0
    for lots in range(1 + (0 if block else limit)):
        if lots:
            bid = bids[level_index]
            price = bid["price_ticks"]
            if not levels or levels[-1]["price_ticks"] != price:
                levels.append({"price_ticks": price, "qty_lots": 0})
            levels[-1]["qty_lots"] += 1
            proceeds += price * tick_size_u
            if levels[-1]["qty_lots"] == bid["qty_lots"]:
                level_index += 1

        remaining = free_ic - lots * lot_ic
        # A sale releases cash immediately, but never increases the next task's budget.
        buy = plan_purchase(book, remaining, required_ic, cash_free_u + proceeds, budget_u, max_price_ticks)
        cost = buy["estimated_cost_u"]
        reason = buy["reason"]
        if reason == "BUDGET_OR_CASH_EXCEEDED":
            reason = "BUDGET_EXCEEDED" if cost > budget_u else "NO_CASH"
        if any(o["qty_lots"] > max_lots for o in buy["orders"]):
            reason = "ORDER_SIZE_LIMIT"
        rebuy_block = future_error or reason
        rejected = market_error or (rebuy_block if p_bps else None)
        score = None if rejected else p_bps * (cost or 0) - BPS * proceeds
        rows.append({
            "sell_lots": lots, "proceeds_u": proceeds, "remaining_ic": remaining,
            "sell_levels": [dict(level) for level in levels],
            "buy_lots": buy["buy_lots"], "rebuy_u": cost, "buy_levels": buy["orders"],
            "rebuy_block": rebuy_block, "reason": rejected, "score": score,
            "expected_net_x10000": None if rejected else BPS * paid_u + score,
            "vs_hold_x10000": None,
        })

    eligible = [row for row in rows if not row["reason"]]
    if rows[0]["score"] is not None:
        for row in eligible:
            row["vs_hold_x10000"] = row["score"] - rows[0]["score"]
    ranked = sorted(eligible, key=lambda row: (row["score"], row["sell_lots"]))
    best = ranked[0]["sell_lots"] if ranked else None
    advantage = ranked[1]["score"] - ranked[0]["score"] if len(ranked) > 1 else None

    threshold = threshold_case = None
    if [r["sell_lots"] for r in eligible] == [0, 1] and all(not r["rebuy_block"] for r in eligible):
        delta = rows[1]["rebuy_u"] - rows[0]["rebuy_u"]
        if delta <= 0:
            threshold_case = "NO_ADDED_COST"
        elif rows[1]["proceeds_u"] > delta:
            threshold_case = "ABOVE_ONE"
        else:
            ratio = Fraction(rows[1]["proceeds_u"], delta)
            threshold = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    if best is None:
        why = "没有可行方案，请检查约束。"
    elif advantage == 0:
        why = "期望净支出相同，优先少卖。"
    elif best == 0:
        why = "保留的期望净支出更低。" if advantage else "当前只有保留可行。"
    else:
        why = f"卖出 {best} 手后的期望净支出最低。"
    return {"plans": rows, "sell_block": block, "bid_depth_lots": depth,
            "recommended_lots": best, "advantage_x10000": advantage, "explanation": why,
            "break_even": threshold, "threshold_case": threshold_case}
