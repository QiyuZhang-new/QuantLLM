#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace tokenx {

using Money = std::int64_t;    // micro-yuan (u), 1 yuan = 1,000,000 u
using Credits = std::int64_t;  // Inference Credits (IC)
using Tick = std::int64_t;     // price ticks, each tick = tick_size_u per lot
using Lots = std::int64_t;     // whole lots, each lot = lot_ic IC
using Seq = std::int64_t;      // monotonic positive sequence
using TsMs = std::int64_t;     // UTC Unix epoch milliseconds

constexpr std::int64_t MAX_SAFE_INT = 9007199254740991LL;

enum class MarketMode { HYBRID, CLOB_ONLY, FBA_ONLY };
enum class InstrumentStatus { PENDING, ACTIVE, EXPIRED };
enum class MarketPhase { CLOB, FBA, EXPIRED };
enum class Side { BUY, SELL };
enum class OrderType { LIMIT, MARKET };
enum class TimeInForce { GTC, IOC, FOK, BATCH };
enum class OrderStatus { OPEN, PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED };
enum class TaskState {
    CREATED,
    PLANNING,
    WAITING_FUNDS,
    WAITING_MARKET,
    RUNNING,
    DRAINING,
    COMPLETED,
    PARTIAL,
    FAILED,
    CANCELLED
};
enum class ReservationState {
    RESERVED,
    DISPATCHED,
    SETTLED,
    RELEASED,
    PENDING_RECONCILIATION
};
enum class ReservationSource { INTERNAL, EXTERNAL };

// Safe checked integer math using __int128
bool in_safe_range(__int128 v);
bool safe_add(std::int64_t a, std::int64_t b, std::int64_t& out);
bool safe_sub(std::int64_t a, std::int64_t b, std::int64_t& out);
bool safe_mul(std::int64_t a, std::int64_t b, std::int64_t& out);
bool ceil_div(std::int64_t a, std::int64_t b, std::int64_t& out);
bool notional_u(Tick px_ticks, Lots qty_lots, Money tick_size_u, Money& out);
bool metered_ic(std::int64_t uncached, std::int64_t cached, std::int64_t output, Credits& out);

// Enum <-> string conversions
std::string to_string(MarketMode v);
std::string to_string(InstrumentStatus v);
std::string to_string(MarketPhase v);
std::string to_string(Side v);
std::string to_string(OrderType v);
std::string to_string(TimeInForce v);
std::string to_string(OrderStatus v);
std::string to_string(TaskState v);
std::string to_string(ReservationState v);
std::string to_string(ReservationSource v);

std::optional<MarketMode> parse_market_mode(std::string_view s);
std::optional<MarketPhase> parse_market_phase(std::string_view s);
std::optional<Side> parse_side(std::string_view s);
std::optional<OrderType> parse_order_type(std::string_view s);
std::optional<TimeInForce> parse_tif(std::string_view s);
std::optional<TaskState> parse_task_state(std::string_view s);
std::optional<ReservationSource> parse_reservation_source(std::string_view s);

// Deterministic ID formatter: prefix + 8-digit zero-padded sequence
std::string format_id(std::string_view prefix, std::int64_t num);

// JSON escaping and lightweight builder
std::string json_escape(std::string_view s);
std::string json_str(std::string_view s);

// Self-contained FIPS 180-4 SHA-256 hex digest
std::string sha256_hex(std::string_view data);

}  // namespace tokenx
