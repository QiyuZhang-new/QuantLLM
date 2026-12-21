#include <cassert>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "tokenx/engine.hpp"

using namespace tokenx;

namespace {

#define TX_CHECK(cond, msg)                                                                  \
    do {                                                                                     \
        if (!(cond)) {                                                                       \
            throw std::runtime_error(std::string("FAIL [") + __func__ + "]: " + (msg));      \
        }                                                                                    \
    } while (0)

CommandEnvelope make_env(Seq& seq, TsMs ts, const std::string& actor, const std::string& role,
                         CommandPayload payload, const std::string& run_id = "test-run") {
    seq++;
    CommandEnvelope e;
    e.cmd_seq = seq;
    e.ts_ms = ts;
    e.run_id = run_id;
    e.command_id = "cmd-" + std::to_string(seq);
    e.actor_id = actor;
    e.actor_role = role;
    e.payload = std::move(payload);
    return e;
}

Engine init_basic_engine(Seq& seq, MarketMode mode = MarketMode::CLOB_ONLY) {
    Engine eng;
    InitRunCmd init;
    init.market_mode = mode;
    init.lot_ic = 1000;
    init.tick_size_u = 100;
    init.fee_bps = 0;
    init.risk.max_qty_lots = 100;
    init.risk.max_open_orders_per_account = 64;
    init.risk.max_price_ticks = 100000;
    init.risk.max_commands_per_second = 500;
    InstrumentDef inst;
    inst.id = "FAST-202612";
    inst.model = "fast-v1";
    inst.start_ms = 1796054400000LL;
    inst.expiry_ms = 1798732800000LL;
    inst.ref_ticks = 100;
    init.instruments.push_back(inst);
    auto r = eng.apply(make_env(seq, 1796054400000LL, "system", "internal", init));
    TX_CHECK(r.accepted, "InitRun must succeed: " + r.code);
    return eng;
}

void test_t01_fixed_point_and_sha256() {
    Money not_u = 0;
    TX_CHECK(notional_u(98, 3, 100, not_u) && not_u == 29400, "3 lots @98 == 29400 u");
    Credits ic = 0;
    TX_CHECK(metered_ic(0, 0, 0, ic) && ic == 0, "0 cached -> 0 IC");
    TX_CHECK(metered_ic(0, 1, 0, ic) && ic == 1, "1 cached -> 1 IC");
    TX_CHECK(metered_ic(0, 9, 0, ic) && ic == 1, "9 cached -> 1 IC");
    TX_CHECK(metered_ic(0, 10, 0, ic) && ic == 1, "10 cached -> 1 IC");
    TX_CHECK(metered_ic(0, 11, 0, ic) && ic == 2, "11 cached -> 2 IC");
    TX_CHECK(metered_ic(500, 1000, 100, ic) && ic == 1000, "500/1000/100 -> 1000 IC");
    TX_CHECK(!notional_u(MAX_SAFE_INT, 2, 100, not_u), "Overflow must be caught");
    TX_CHECK(sha256_hex("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
             "SHA-256 test vector mismatch");
}

void test_t02_fifo_priority() {
    Seq seq = 0;
    Engine eng = init_basic_engine(seq);
    TsMs t = 1796086801000LL;
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"A", "trader", 0, "FAST-202612", 3000, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"B", "trader", 0, "FAST-202612", 3000, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"C", "trader", 100000, "FAST-202612", 0, 0}));

    auto ra = eng.apply(make_env(seq, t + 1, "A", "trader",
        PlaceOrderCmd{"A", "a1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 95, 3, {}, {}, {}}));
    auto rb = eng.apply(make_env(seq, t + 2, "B", "trader",
        PlaceOrderCmd{"B", "b1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 95, 3, {}, {}, {}}));
    auto rc = eng.apply(make_env(seq, t + 3, "C", "trader",
        PlaceOrderCmd{"C", "c1", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::GTC, false, 95, 4, {}, {}, {}}));

    TX_CHECK(ra.accepted && rb.accepted && rc.accepted, "All orders accepted");
    int trades = 0;
    for (const auto& ev : rc.events) {
        if (ev.kind == "TradeExecuted") {
            trades++;
            if (trades == 1) TX_CHECK(ev.payload_json.find("\"qty_lots\":3") != std::string::npos, "First fill A 3 lots");
            if (trades == 2) TX_CHECK(ev.payload_json.find("\"qty_lots\":1") != std::string::npos, "Second fill B 1 lot");
        }
    }
    TX_CHECK(trades == 2, "Expected 2 trades");
    TX_CHECK(eng.book_snapshot_json("FAST-202612", 10).find("\"qty_lots\":2") != std::string::npos,
             "Level remaining must be 2 lots");
    TX_CHECK(!eng.check_all_invariants().has_value(), "Invariants must hold");
}

void test_t03_two_level_clob_and_cancel() {
    Seq seq = 0;
    Engine eng = init_basic_engine(seq);
    TsMs t = 1796086801000LL;
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"A", "trader", 0, "FAST-202612", 2000, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"B", "trader", 0, "FAST-202612", 3000, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"C", "trader", 80000, "FAST-202612", 0, 0}));

    eng.apply(make_env(seq, t + 1, "A", "trader",
        PlaceOrderCmd{"A", "a1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 96, 2, {}, {}, {}}));
    eng.apply(make_env(seq, t + 2, "B", "trader",
        PlaceOrderCmd{"B", "b1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 99, 3, {}, {}, {}}));
    auto rc = eng.apply(make_env(seq, t + 3, "C", "trader",
        PlaceOrderCmd{"C", "c1", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::GTC, false, 100, 6, {}, {}, {}}));

    TX_CHECK(rc.accepted, "C order accepted");
    TX_CHECK(rc.result_json.find("\"cash_held_u\":10000") != std::string::npos, "Remaining 1 lot holds 10000 u");
    TX_CHECK(eng.account_balances_json("C").find("\"cash_free_u\":21100") != std::string::npos, "C free cash 21100 u");
    TX_CHECK(eng.account_balances_json("C").find("\"free_ic\":5000") != std::string::npos, "C free_ic 5000");

    auto rx = eng.apply(make_env(seq, t + 4, "C", "trader", CancelOrderCmd{"C", "o-00000003", "USER_CANCEL"}));
    TX_CHECK(rx.accepted, "Cancel remainder succeeded");
    TX_CHECK(eng.account_balances_json("C").find("\"cash_free_u\":31100") != std::string::npos, "C free cash 31100 u");
    TX_CHECK(eng.account_balances_json("A").find("\"cash_free_u\":19200") != std::string::npos, "A cash 19200 u");
    TX_CHECK(eng.account_balances_json("B").find("\"cash_free_u\":29700") != std::string::npos, "B cash 29700 u");
}

void test_t04_t05_t06_t07_order_semantics() {
    Seq seq = 0;
    Engine eng = init_basic_engine(seq);
    TsMs t = 1796086801000LL;
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"A", "trader", 100000, "FAST-202612", 5000, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"B", "trader", 100000, "FAST-202612", 5000, 0}));

    // T04: 3 lots ask, FOK 4 fails without mutating, IOC 4 fills 3 & cancels 1
    eng.apply(make_env(seq, t + 1, "A", "trader",
        PlaceOrderCmd{"A", "a1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 96, 3, {}, {}, {}}));
    std::string digest_before = eng.state_digest();
    auto r_fok = eng.apply(make_env(seq, t + 2, "B", "trader",
        PlaceOrderCmd{"B", "b-fok", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::FOK, false, 100, 4, {}, {}, {}}));
    TX_CHECK(!r_fok.accepted && r_fok.code == "FOK_UNFILLED", "FOK must fail FOK_UNFILLED");
    TX_CHECK(eng.account_balances_json("B").find("\"cash_order_u\":0") != std::string::npos, "FOK leaves zero hold");
    TX_CHECK(eng.book_snapshot_json("FAST-202612").find("\"qty_lots\":3") != std::string::npos, "Book untouched after FOK");

    // T05: POST_ONLY crossing 96 rejected; MARKET without protection price rejected
    auto r_po = eng.apply(make_env(seq, t + 3, "B", "trader",
        PlaceOrderCmd{"B", "b-po", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::GTC, true, 96, 1, {}, {}, {}}));
    TX_CHECK(!r_po.accepted && r_po.code == "POST_ONLY_CROSS", "POST_ONLY crossing must reject");
    auto r_mkt0 = eng.apply(make_env(seq, t + 4, "B", "trader",
        PlaceOrderCmd{"B", "b-mkt0", "FAST-202612", Side::BUY, OrderType::MARKET, TimeInForce::IOC, false, 0, 1, {}, {}, {}}));
    TX_CHECK(!r_mkt0.accepted && r_mkt0.code == "BAD_TICK", "MARKET without protection price rejected");

    // IOC fills 3, cancels 1
    auto r_ioc = eng.apply(make_env(seq, t + 5, "B", "trader",
        PlaceOrderCmd{"B", "b-ioc", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::IOC, false, 100, 4, {}, {}, {}}));
    TX_CHECK(r_ioc.accepted, "IOC accepted");
    TX_CHECK(r_ioc.result_json.find("\"filled_lots\":3") != std::string::npos &&
             r_ioc.result_json.find("\"cancelled_lots\":1") != std::string::npos, "IOC 3 filled 1 cancelled");

    // T06: STP: A sells 1 @95, B sells 2 @96; B tries FOK 3 -> rejected, then GTC 3 -> fills 1 from A, cancels 2 on STP
    eng.apply(make_env(seq, t + 6, "A", "trader",
        PlaceOrderCmd{"A", "a2", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 95, 1, {}, {}, {}}));
    eng.apply(make_env(seq, t + 7, "B", "trader",
        PlaceOrderCmd{"B", "b-rest", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 96, 2, {}, {}, {}}));
    auto r_stp_fok = eng.apply(make_env(seq, t + 8, "B", "trader",
        PlaceOrderCmd{"B", "b-stp-fok", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::FOK, false, 96, 3, {}, {}, {}}));
    TX_CHECK(!r_stp_fok.accepted && r_stp_fok.code == "FOK_UNFILLED", "FOK blocked by STP rejected wholesale");
    auto r_stp_gtc = eng.apply(make_env(seq, t + 9, "B", "trader",
        PlaceOrderCmd{"B", "b-stp-gtc", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::GTC, false, 96, 3, {}, {}, {}}));
    TX_CHECK(r_stp_gtc.accepted, "GTC STP partially fills against A then cancels remainder");
    TX_CHECK(r_stp_gtc.result_json.find("\"filled_lots\":1") != std::string::npos &&
             r_stp_gtc.result_json.find("\"cancelled_lots\":2") != std::string::npos &&
             r_stp_gtc.result_json.find("\"reason\":\"SELF_TRADE\"") != std::string::npos,
             "STP filled 1 cancelled 2 reason SELF_TRADE");

    // T07: Replace fails on insufficient balance leaving old order intact; valid replace succeeds; terminal re-cancel fails
    auto r_rep_fail = eng.apply(make_env(seq, t + 10, "B", "trader",
        ReplaceOrderCmd{"B", "o-00000004",
            PlaceOrderCmd{"B", "b-rep-bad", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 97, 99, {}, {}, {}}}));
    TX_CHECK(!r_rep_fail.accepted && r_rep_fail.code == "NO_CREDIT", "Replace exceeding IC rejected");
    TX_CHECK(eng.order_json("o-00000004").find("\"status\":\"OPEN\"") != std::string::npos, "Old order untouched");

    auto r_rep_ok = eng.apply(make_env(seq, t + 11, "B", "trader",
        ReplaceOrderCmd{"B", "o-00000004",
            PlaceOrderCmd{"B", "b-rep-ok", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 97, 2, {}, {}, {}}}));
    TX_CHECK(r_rep_ok.accepted, "Valid replace accepted");
    auto r_recancel = eng.apply(make_env(seq, t + 12, "B", "trader", CancelOrderCmd{"B", "o-00000004", "RETRY"}));
    TX_CHECK(!r_recancel.accepted && r_recancel.code == "ORDER_TERMINAL", "Terminal re-cancel rejected");
    TX_CHECK(!eng.check_all_invariants().has_value(), "Invariants must hold");
}

void test_t08_t09_fba_and_prorata() {
    Seq seq = 0;
    Engine eng = init_basic_engine(seq, MarketMode::HYBRID);
    TsMs t = 1796086500000LL;
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"B1", "trader", 100000, "FAST-202612", 0, 0}));
    eng.apply(make_env(seq, t, "sys", "internal", IssueQuotaCmd{"S1", "trader", 0, "FAST-202612", 10000, 0}));

    eng.apply(make_env(seq, t, "sys", "internal", OpenAuctionCmd{"FAST-202612", "fba-1", 8}));
    // Buys: 10x1, 9x2, 8x2
    eng.apply(make_env(seq, t + 1, "B1", "trader", PlaceOrderCmd{"B1", "b1", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 10, 1, {}, {}, {}}));
    eng.apply(make_env(seq, t + 2, "B1", "trader", PlaceOrderCmd{"B1", "b2", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 9, 2, {}, {}, {}}));
    eng.apply(make_env(seq, t + 3, "B1", "trader", PlaceOrderCmd{"B1", "b3", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 8, 2, {}, {}, {}}));
    // T09: opposite side by B1 rejected!
    auto r_opp = eng.apply(make_env(seq, t + 4, "B1", "trader", PlaceOrderCmd{"B1", "b-opp", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 8, 1, {}, {}, {}}));
    TX_CHECK(!r_opp.accepted && r_opp.code == "BATCH_SIDE_CONFLICT", "Opposite side in FBA rejected");

    // Sells: 6x1, 7x1, 8x2, 9x2
    eng.apply(make_env(seq, t + 5, "S1", "trader", PlaceOrderCmd{"S1", "s1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 6, 1, {}, {}, {}}));
    eng.apply(make_env(seq, t + 6, "S1", "trader", PlaceOrderCmd{"S1", "s2", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 7, 1, {}, {}, {}}));
    eng.apply(make_env(seq, t + 7, "S1", "trader", PlaceOrderCmd{"S1", "s3", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 8, 2, {}, {}, {}}));
    eng.apply(make_env(seq, t + 8, "S1", "trader", PlaceOrderCmd{"S1", "s4", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 9, 2, {}, {}, {}}));

    auto clr = eng.apply(make_env(seq, t + 9, "sys", "internal", ClearAuctionCmd{"FAST-202612", "fba-1", MarketPhase::CLOB}));
    TX_CHECK(clr.accepted, "ClearAuction accepted");
    TX_CHECK(clr.result_json.find("\"px_ticks\":8") != std::string::npos &&
             clr.result_json.find("\"qty_lots\":4") != std::string::npos, "FBA cleared 4 lots @8");
    // b3 (o-00000003) should have filled 1, cancelled 1
    TX_CHECK(eng.order_json("o-00000003").find("\"filled_lots\":1") != std::string::npos &&
             eng.order_json("o-00000003").find("\"cancelled_lots\":1") != std::string::npos, "b3 filled 1 cancelled 1");

    // Marginal pro-rata split: 5, 3, 2 allocating 6 -> 3, 2, 1
    eng.apply(make_env(seq, t + 10, "sys", "internal", OpenAuctionCmd{"FAST-202612", "fba-2", 10}));
    eng.apply(make_env(seq, t + 11, "B1", "trader", PlaceOrderCmd{"B1", "p1", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 10, 5, {}, {}, {}}));
    eng.apply(make_env(seq, t + 12, "B1", "trader", PlaceOrderCmd{"B1", "p2", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 10, 3, {}, {}, {}}));
    eng.apply(make_env(seq, t + 13, "B1", "trader", PlaceOrderCmd{"B1", "p3", "FAST-202612", Side::BUY, OrderType::LIMIT, TimeInForce::BATCH, false, 10, 2, {}, {}, {}}));
    eng.apply(make_env(seq, t + 14, "S1", "trader", PlaceOrderCmd{"S1", "ps1", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::BATCH, false, 10, 6, {}, {}, {}}));
    auto clr2 = eng.apply(make_env(seq, t + 15, "sys", "internal", ClearAuctionCmd{"FAST-202612", "fba-2", MarketPhase::CLOB}));
    TX_CHECK(clr2.accepted && clr2.result_json.find("\"qty_lots\":6") != std::string::npos, "Second FBA cleared 6 lots");
    TX_CHECK(eng.order_json("o-00000008").find("\"filled_lots\":3") != std::string::npos, "p1 filled 3");
    TX_CHECK(eng.order_json("o-00000009").find("\"filled_lots\":2") != std::string::npos, "p2 filled 2");
    TX_CHECK(eng.order_json("o-00000010").find("\"filled_lots\":1") != std::string::npos, "p3 filled 1");
    TX_CHECK(!eng.check_all_invariants().has_value(), "Invariants must hold");
}

void test_t11_t12_expiry_and_snapshot() {
    // §13.2 Expiry test case: 5000 IC, T-3s sell 2 lots, T-2s reserve 1500 & dispatch, T expire, T+2s settle 900 -> used=900, expired=4100
    Seq seq = 0;
    Engine eng = init_basic_engine(seq, MarketMode::CLOB_ONLY);
    TsMs T = 1798732800000LL;
    eng.apply(make_env(seq, T - 10000, "sys", "internal", IssueQuotaCmd{"U1", "trader", 50000, "FAST-202612", 5000, 0}));
    eng.apply(make_env(seq, T - 5000, "U1", "trader",
        CreateTaskCmd{"tk-1", "ctk-1", "U1", "CODE_EVAL", "wl-1", 1, 10000, T + 5000, "DEADLINE", 7800, false, false, 1, 5, 200, {}, false, {"FAST-202612"}, {}}));

    eng.apply(make_env(seq, T - 3000, "U1", "trader",
        PlaceOrderCmd{"U1", "u-sell", "FAST-202612", Side::SELL, OrderType::LIMIT, TimeInForce::GTC, false, 90, 2, {}, {}, {}}));
    eng.apply(make_env(seq, T - 2000, "sys", "internal",
        ReserveCallCmd{"res-1", "U1", "tk-1", "item-1", 1, ReservationSource::INTERNAL, "FAST-202612", "mock-fast", "q1", 1500, 0, 1000, 100, T + 5000}));
    eng.apply(make_env(seq, T - 1900, "sys", "internal", MarkDispatchedCmd{"res-1", "mock-fast"}));

    // Snapshot & restore round-trip before expiry
    std::string snap = eng.snapshot_json();
    std::string dig1 = eng.state_digest();
    Engine eng2;
    std::string rerr;
    TX_CHECK(eng2.restore_json(snap, rerr), "Restore failed: " + rerr);
    TX_CHECK(eng2.state_digest() == dig1, "Restored digest must match original");

    // Branch 1: Settle 900 IC after expiry + duplicate receipt
    eng.apply(make_env(seq, T, "sys", "internal", ExpireInstrumentCmd{"FAST-202612"}));
    TX_CHECK(eng.account_balances_json("U1").find("\"expired_ic\":3500") != std::string::npos, "3500 expired at T");
    TX_CHECK(eng.account_balances_json("U1").find("\"call_ic\":1500") != std::string::npos, "1500 remains in call_ic");

    auto rs = eng.apply(make_env(seq, T + 2000, "sys", "internal",
        SettleCallCmd{"res-1", "rcpt-1", "mock-fast", 1, 500, 0, 100, 0, false, true}));  // 500 uncached + 100*4 = 900 IC
    TX_CHECK(rs.accepted, "Post-expiry settle accepted");
    auto bal = eng.account_balances_json("U1");
    TX_CHECK(bal.find("\"used_ic\":900") != std::string::npos &&
             bal.find("\"expired_ic\":4100") != std::string::npos &&
             bal.find("\"call_ic\":0") != std::string::npos &&
             bal.find("\"free_ic\":0") != std::string::npos, "Post-expiry balances exact (used=900, exp=4100)");

    // Duplicate receipt idempotent
    auto rs_dup = eng.apply(make_env(seq, T + 2100, "sys", "internal",
        SettleCallCmd{"res-1", "rcpt-1", "mock-fast", 1, 500, 0, 100, 0, false, true}));
    TX_CHECK(rs_dup.accepted && rs_dup.code == "IDEMPOTENT_REPLAY", "Duplicate receipt idempotent");
    TX_CHECK(eng.account_balances_json("U1").find("\"used_ic\":900") != std::string::npos, "No double consumption");

    // Branch 2 (on restored eng2): FailCall not_executed=true after expiry -> used=0, expired=5000
    Seq seq2 = eng2.last_cmd_seq();
    eng2.apply(make_env(seq2, T, "sys", "internal", ExpireInstrumentCmd{"FAST-202612"}));
    auto rf = eng2.apply(make_env(seq2, T + 2000, "sys", "internal",
        FailCallCmd{"res-1", "rcpt-fail", true, false, "NOT_EXECUTED"}));
    TX_CHECK(rf.accepted, "FailCall after expiry accepted");
    auto bal2 = eng2.account_balances_json("U1");
    TX_CHECK(bal2.find("\"used_ic\":0") != std::string::npos &&
             bal2.find("\"expired_ic\":5000") != std::string::npos &&
             bal2.find("\"call_ic\":0") != std::string::npos, "FailCall post-expiry yields used=0 expired=5000");
}

void run_all_cpp_tests() {
    test_t01_fixed_point_and_sha256();
    test_t02_fifo_priority();
    test_t03_two_level_clob_and_cancel();
    test_t04_t05_t06_t07_order_semantics();
    test_t08_t09_fba_and_prorata();
    test_t11_t12_expiry_and_snapshot();
}

}  // namespace

#ifdef TOKENX_PY_TEST_RUNNER
#define PY_SSIZE_T_CLEAN
#include <Python.h>

static PyObject* py_run_all(PyObject* Py_UNUSED(self), PyObject* Py_UNUSED(args)) {
    try {
        run_all_cpp_tests();
    } catch (const std::exception& ex) {
        PyErr_SetString(PyExc_AssertionError, ex.what());
        return nullptr;
    }
    Py_RETURN_TRUE;
}

static PyMethodDef test_methods[] = {
    {"run_all", py_run_all, METH_NOARGS, "Run all native C++20 core unit tests."},
    {nullptr, nullptr, 0, nullptr}
};

static struct PyModuleDef test_mod = {
    PyModuleDef_HEAD_INIT, "_core_tests", "TokenX C++20 unit test runner", -1, test_methods,
    nullptr, nullptr, nullptr, nullptr
};

PyMODINIT_FUNC PyInit__core_tests(void) {
    return PyModule_Create(&test_mod);
}
#else
int main() {
    try {
        run_all_cpp_tests();
        std::cout << "All C++20 TokenX core unit tests PASSED.\n";
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << ex.what() << "\n";
        return 1;
    }
}
#endif
