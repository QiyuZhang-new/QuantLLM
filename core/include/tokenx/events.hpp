#pragma once

#include <string>
#include <vector>
#include "tokenx/types.hpp"

namespace tokenx {

struct Event {
    int v = 1;
    Seq seq = 0;
    Seq cmd_seq = 0;
    TsMs ts_ms = 0;
    std::string kind;
    std::string payload_json;
};

struct ApplyResult {
    bool accepted = false;
    bool fatal_invariant_failure = false;
    std::string code;
    std::string message;
    std::string details_json = "{}";
    std::string result_json = "{}";
    std::vector<Event> events;
};

// Lightweight canonical JSON object builder (caller emits fields in desired order)
class JsonObj {
public:
    JsonObj() { buf_.reserve(256); buf_.push_back('{'); }

    void add_str(std::string_view k, std::string_view v) {
        sep();
        buf_.append(json_str(k));
        buf_.push_back(':');
        buf_.append(json_str(v));
    }

    void add_opt_str(std::string_view k, const std::optional<std::string>& v) {
        if (v.has_value()) {
            add_str(k, *v);
        } else {
            add_null(k);
        }
    }

    void add_int(std::string_view k, std::int64_t v) {
        sep();
        buf_.append(json_str(k));
        buf_.push_back(':');
        buf_.append(std::to_string(v));
    }

    void add_opt_int(std::string_view k, const std::optional<std::int64_t>& v) {
        if (v.has_value()) {
            add_int(k, *v);
        } else {
            add_null(k);
        }
    }

    void add_bool(std::string_view k, bool v) {
        sep();
        buf_.append(json_str(k));
        buf_.push_back(':');
        buf_.append(v ? "true" : "false");
    }

    void add_null(std::string_view k) {
        sep();
        buf_.append(json_str(k));
        buf_.append(":null");
    }

    void add_raw(std::string_view k, std::string_view raw_json) {
        sep();
        buf_.append(json_str(k));
        buf_.push_back(':');
        buf_.append(raw_json);
    }

    std::string finish() {
        buf_.push_back('}');
        return std::move(buf_);
    }

private:
    void sep() {
        if (!first_) buf_.push_back(',');
        first_ = false;
    }
    bool first_ = true;
    std::string buf_;
};

}  // namespace tokenx
