#pragma once

#include <cstdint>
#include <map>
#include <string>
#include "tokenx/commands.hpp"
#include "tokenx/types.hpp"

namespace tokenx {

struct RateLimiterState {
    // account_id -> (sim_second, count)
    std::map<std::string, std::pair<std::int64_t, std::int64_t>> cmd_rate_window;

    bool check_and_increment(const std::string& account_id, TsMs ts_ms, std::int64_t max_per_sec) {
        if (max_per_sec <= 0) return true;
        std::int64_t sec = ts_ms / 1000;
        auto it = cmd_rate_window.find(account_id);
        if (it == cmd_rate_window.end() || it->second.first != sec) {
            cmd_rate_window[account_id] = {sec, 1};
            return true;
        }
        if (it->second.second >= max_per_sec) {
            return false;
        }
        it->second.second += 1;
        return true;
    }
};

}  // namespace tokenx
