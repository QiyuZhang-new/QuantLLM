#include "tokenx/types.hpp"

#include <array>
#include <cstdio>
#include <cstring>
#include <sstream>

namespace tokenx {

bool in_safe_range(__int128 v) {
    return v >= -static_cast<__int128>(MAX_SAFE_INT) && v <= static_cast<__int128>(MAX_SAFE_INT);
}

bool safe_add(std::int64_t a, std::int64_t b, std::int64_t& out) {
    __int128 r = static_cast<__int128>(a) + static_cast<__int128>(b);
    if (!in_safe_range(r)) return false;
    out = static_cast<std::int64_t>(r);
    return true;
}

bool safe_sub(std::int64_t a, std::int64_t b, std::int64_t& out) {
    __int128 r = static_cast<__int128>(a) - static_cast<__int128>(b);
    if (!in_safe_range(r)) return false;
    out = static_cast<std::int64_t>(r);
    return true;
}

bool safe_mul(std::int64_t a, std::int64_t b, std::int64_t& out) {
    __int128 r = static_cast<__int128>(a) * static_cast<__int128>(b);
    if (!in_safe_range(r)) return false;
    out = static_cast<std::int64_t>(r);
    return true;
}

bool ceil_div(std::int64_t a, std::int64_t b, std::int64_t& out) {
    if (a < 0 || b <= 0) return false;
    __int128 r = (static_cast<__int128>(a) + static_cast<__int128>(b) - 1) / static_cast<__int128>(b);
    if (!in_safe_range(r)) return false;
    out = static_cast<std::int64_t>(r);
    return true;
}

bool notional_u(Tick px_ticks, Lots qty_lots, Money tick_size_u, Money& out) {
    if (px_ticks < 0 || qty_lots < 0 || tick_size_u <= 0) return false;
    __int128 r = static_cast<__int128>(px_ticks) * static_cast<__int128>(qty_lots) * static_cast<__int128>(tick_size_u);
    if (!in_safe_range(r)) return false;
    out = static_cast<Money>(r);
    return true;
}

bool metered_ic(std::int64_t uncached, std::int64_t cached, std::int64_t output, Credits& out) {
    if (uncached < 0 || cached < 0 || output < 0) return false;
    __int128 num = static_cast<__int128>(10) * static_cast<__int128>(uncached) +
                   static_cast<__int128>(cached) +
                   static_cast<__int128>(40) * static_cast<__int128>(output);
    __int128 res = (num + 9) / 10;
    if (!in_safe_range(res)) return false;
    out = static_cast<Credits>(res);
    return true;
}

std::string to_string(MarketMode v) {
    switch (v) {
        case MarketMode::HYBRID: return "HYBRID";
        case MarketMode::CLOB_ONLY: return "CLOB_ONLY";
        case MarketMode::FBA_ONLY: return "FBA_ONLY";
    }
    return "HYBRID";
}

std::string to_string(InstrumentStatus v) {
    switch (v) {
        case InstrumentStatus::PENDING: return "PENDING";
        case InstrumentStatus::ACTIVE: return "ACTIVE";
        case InstrumentStatus::EXPIRED: return "EXPIRED";
    }
    return "ACTIVE";
}

std::string to_string(MarketPhase v) {
    switch (v) {
        case MarketPhase::CLOB: return "CLOB";
        case MarketPhase::FBA: return "FBA";
        case MarketPhase::EXPIRED: return "EXPIRED";
    }
    return "CLOB";
}

std::string to_string(Side v) {
    return v == Side::BUY ? "BUY" : "SELL";
}

std::string to_string(OrderType v) {
    return v == OrderType::LIMIT ? "LIMIT" : "MARKET";
}

std::string to_string(TimeInForce v) {
    switch (v) {
        case TimeInForce::GTC: return "GTC";
        case TimeInForce::IOC: return "IOC";
        case TimeInForce::FOK: return "FOK";
        case TimeInForce::BATCH: return "BATCH";
    }
    return "GTC";
}

std::string to_string(OrderStatus v) {
    switch (v) {
        case OrderStatus::OPEN: return "OPEN";
        case OrderStatus::PARTIALLY_FILLED: return "PARTIALLY_FILLED";
        case OrderStatus::FILLED: return "FILLED";
        case OrderStatus::CANCELLED: return "CANCELLED";
        case OrderStatus::REJECTED: return "REJECTED";
    }
    return "OPEN";
}

std::string to_string(TaskState v) {
    switch (v) {
        case TaskState::CREATED: return "CREATED";
        case TaskState::PLANNING: return "PLANNING";
        case TaskState::WAITING_FUNDS: return "WAITING_FUNDS";
        case TaskState::WAITING_MARKET: return "WAITING_MARKET";
        case TaskState::RUNNING: return "RUNNING";
        case TaskState::DRAINING: return "DRAINING";
        case TaskState::COMPLETED: return "COMPLETED";
        case TaskState::PARTIAL: return "PARTIAL";
        case TaskState::FAILED: return "FAILED";
        case TaskState::CANCELLED: return "CANCELLED";
    }
    return "CREATED";
}

std::string to_string(ReservationState v) {
    switch (v) {
        case ReservationState::RESERVED: return "RESERVED";
        case ReservationState::DISPATCHED: return "DISPATCHED";
        case ReservationState::SETTLED: return "SETTLED";
        case ReservationState::RELEASED: return "RELEASED";
        case ReservationState::PENDING_RECONCILIATION: return "PENDING_RECONCILIATION";
    }
    return "RESERVED";
}

std::string to_string(ReservationSource v) {
    return v == ReservationSource::INTERNAL ? "INTERNAL" : "EXTERNAL";
}

std::optional<MarketMode> parse_market_mode(std::string_view s) {
    if (s == "HYBRID") return MarketMode::HYBRID;
    if (s == "CLOB_ONLY") return MarketMode::CLOB_ONLY;
    if (s == "FBA_ONLY") return MarketMode::FBA_ONLY;
    return std::nullopt;
}

std::optional<MarketPhase> parse_market_phase(std::string_view s) {
    if (s == "CLOB") return MarketPhase::CLOB;
    if (s == "FBA") return MarketPhase::FBA;
    if (s == "EXPIRED") return MarketPhase::EXPIRED;
    return std::nullopt;
}

std::optional<Side> parse_side(std::string_view s) {
    if (s == "BUY") return Side::BUY;
    if (s == "SELL") return Side::SELL;
    return std::nullopt;
}

std::optional<OrderType> parse_order_type(std::string_view s) {
    if (s == "LIMIT") return OrderType::LIMIT;
    if (s == "MARKET") return OrderType::MARKET;
    return std::nullopt;
}

std::optional<TimeInForce> parse_tif(std::string_view s) {
    if (s == "GTC") return TimeInForce::GTC;
    if (s == "IOC") return TimeInForce::IOC;
    if (s == "FOK") return TimeInForce::FOK;
    if (s == "BATCH") return TimeInForce::BATCH;
    return std::nullopt;
}

std::optional<TaskState> parse_task_state(std::string_view s) {
    if (s == "CREATED") return TaskState::CREATED;
    if (s == "PLANNING") return TaskState::PLANNING;
    if (s == "WAITING_FUNDS") return TaskState::WAITING_FUNDS;
    if (s == "WAITING_MARKET") return TaskState::WAITING_MARKET;
    if (s == "RUNNING") return TaskState::RUNNING;
    if (s == "DRAINING") return TaskState::DRAINING;
    if (s == "COMPLETED") return TaskState::COMPLETED;
    if (s == "PARTIAL") return TaskState::PARTIAL;
    if (s == "FAILED") return TaskState::FAILED;
    if (s == "CANCELLED") return TaskState::CANCELLED;
    return std::nullopt;
}

std::optional<ReservationSource> parse_reservation_source(std::string_view s) {
    if (s == "INTERNAL") return ReservationSource::INTERNAL;
    if (s == "EXTERNAL") return ReservationSource::EXTERNAL;
    return std::nullopt;
}

std::string format_id(std::string_view prefix, std::int64_t num) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%08lld", static_cast<long long>(num));
    std::string out(prefix);
    out.append(buf);
    return out;
}

std::string json_escape(std::string_view s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out.append("\\\""); break;
            case '\\': out.append("\\\\"); break;
            case '\b': out.append("\\b"); break;
            case '\f': out.append("\\f"); break;
            case '\n': out.append("\\n"); break;
            case '\r': out.append("\\r"); break;
            case '\t': out.append("\\t"); break;
            default:
                if (c < 0x20) {
                    char hex[8];
                    std::snprintf(hex, sizeof(hex), "\\u%04x", c);
                    out.append(hex);
                } else {
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

std::string json_str(std::string_view s) {
    std::string out;
    out.reserve(s.size() + 2);
    out.push_back('"');
    out.append(json_escape(s));
    out.push_back('"');
    return out;
}

namespace {

constexpr std::array<std::uint32_t, 64> K256 = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
};

inline std::uint32_t rotr(std::uint32_t x, std::uint32_t n) {
    return (x >> n) | (x << (32 - n));
}

}  // namespace

std::string sha256_hex(std::string_view data) {
    std::uint32_t h[8] = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    };

    const std::uint64_t bit_len = static_cast<std::uint64_t>(data.size()) * 8ULL;
    std::vector<std::uint8_t> msg(data.begin(), data.end());
    msg.push_back(0x80);
    while ((msg.size() % 64) != 56) {
        msg.push_back(0x00);
    }
    for (int i = 7; i >= 0; --i) {
        msg.push_back(static_cast<std::uint8_t>((bit_len >> (i * 8)) & 0xFF));
    }

    std::uint32_t w[64];
    for (std::size_t chunk = 0; chunk < msg.size(); chunk += 64) {
        for (int i = 0; i < 16; ++i) {
            w[i] = (static_cast<std::uint32_t>(msg[chunk + i * 4]) << 24) |
                   (static_cast<std::uint32_t>(msg[chunk + i * 4 + 1]) << 16) |
                   (static_cast<std::uint32_t>(msg[chunk + i * 4 + 2]) << 8) |
                   (static_cast<std::uint32_t>(msg[chunk + i * 4 + 3]));
        }
        for (int i = 16; i < 64; ++i) {
            std::uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
            std::uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }

        std::uint32_t a = h[0], b = h[1], c = h[2], d = h[3];
        std::uint32_t e = h[4], f = h[5], g = h[6], hh = h[7];

        for (int i = 0; i < 64; ++i) {
            std::uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
            std::uint32_t ch = (e & f) ^ ((~e) & g);
            std::uint32_t temp1 = hh + S1 + ch + K256[i] + w[i];
            std::uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
            std::uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            std::uint32_t temp2 = S0 + maj;

            hh = g;
            g = f;
            f = e;
            e = d + temp1;
            d = c;
            c = b;
            b = a;
            a = temp1 + temp2;
        }

        h[0] += a; h[1] += b; h[2] += c; h[3] += d;
        h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
    }

    static const char hex_chars[] = "0123456789abcdef";
    std::string hex;
    hex.reserve(64);
    for (int i = 0; i < 8; ++i) {
        for (int j = 7; j >= 0; --j) {
            hex.push_back(hex_chars[(h[i] >> (j * 4)) & 0xF]);
        }
    }
    return hex;
}

}  // namespace tokenx
