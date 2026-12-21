# TokenX 开发进度与工程验收记录 (`docs/progress.md`)

> 测试环境：`macOS-26.3.2-arm64` · Apple Clang 21.0.0 (`-std=c++20 -O2`) · Python 3.9.6 · SQLite 3.51.0 (WAL + `synchronous=FULL`)

## 里程碑完成清单 (M0–M8)

| 工作包 | 完成的测试编号 | 实测命令 | 状态 | 说明 |
|---|---|---|---|---|
| M0 仓库与契约 | T01 | `make bootstrap && make test-core` | PASS | 目录、strict YAML 配置、SQL DDL、OpenAPI 3.1 导出、原生 C++20 扩展编译 0 warning |
| M1 连续现货 | T02–T07, T11, T25, `golden.jsonl` | `make test-core` + `tests/test_property.py` | PASS | CLOB 价格时间优先、STP、FOK/IOC/POST_ONLY/MARKET 保护价、原子 Replace、10 种子×520 混合命令对照参考簿 |
| M2 事件日志与恢复 | T15–T17 | `tests/test_journal_recovery.py` | PASS | SQLite WAL 单事务提交、幂等去重与 409 冲突、写盘前/写事件中故障注入回滚、`outbox=SENDING`、最新快照损坏回退 |
| M3 集合竞价与过期 | T08–T12, T20 | `tests/test_core_unit.py` + `tests/test_property.py` + `tests/test_simulation_market.py` | PASS | FBA 线性扫价与最大余数按序分配、40 组穷举校验、日历优先级(到期>截止>出清)、在途到期结算、`smoke_market` 精确对账 |
| M4 母单与消费 | T13–T16 | `tests/test_tasks_execution.py` | PASS | `task_mix` 29000u(4/4) 与 27999u(3/4 PARTIAL) 精确验收、暖缓存 `KEEP_WARM_CACHE`/TTL 过期切换、断供 failover、TPM=0 防除零 |
| M5 多主体与行情 | T18, T21, T26 | `tests/test_simulation_market.py` | PASS | OHLCV+VWAP 去重与上海日线分桶、`market100` 初始 7,690,000 IC/合约 & 2,000,000,000 u、双跑摘要一致、临期做市安全规则 |
| M6 联调终端 | T19, T22, T25 | `make e2e` (`tests/test_api_ws_e2e.py`) | PASS | 全量 REST API、HttpOnly+CSRF+RBAC、RFC 6455 WS (`cut_seq`+`prev_seq`)、五页零 CDN 离线终端、课堂全流程 + 只读回放 |
| M7 P1 离线适配 | T23, T24 | `tests/test_quotes_tpi.py` | PASS | OpenRouter 离线夹具 70 ticks & TPI-ALL 120.0000 回归、重复/缺失/overrides/429/过期标记、LocalProvider 关闭零外发、超额转对账 |
| M8 交付与基准 | 全部 T01–T26 | `make test && make bench` | PASS | 21/21 单元测试组全绿、实测压测报告、可复现全月与烟雾运行日志、`README.md` 与 `docs/demo_script.md` 就绪 |

## 实测性能报告 (§13.3)

运行命令：`make bench`

### 1. C++20 单写内核混合压测 (Release `-O2`, 含 Python C-API 绑定与全量双边分录事件序列化)
- 预热：`10,000` 条；统计：`100,000` 条混合命令（50% GTC、25% CANCEL、20% IOC、5% REPLACE）
- 负载预生成耗时：`0.1349 s`
- 核心执行耗时：`1.3308 s` → **75,140.2 ops/sec**
- 受理：`81,134` · 业务拒绝：`18,866` (18.87%) · 成交笔数：`37,611` · 守恒校验：`OK`

### 2. FBA 集合竞价单次出清耗时
| 批内委托数 | 出清耗时 | 出清价 (ticks) | 出清量 (lots) | 成交笔数 |
|---:|---:|---:|---:|---:|
| 100 | `0.510 ms` | 102 | 84 | 45 |
| 1,000 | `4.814 ms` | 100 | 707 | 409 |
| 10,000 | `53.981 ms` | 100 | 7,659 | 4,300 |

### 3. 端到端全月仿真 (`market100`, 100 账户, 2026-12-01 至 2027-01-01, 开启 SQLite WAL `synchronous=FULL`)
- **2 天快速基准**：`5,200` 命令 / `19,259` 事件 / `1.205 s` (`4,314.6 cmd/s`) · 回放校验 `3.707 s` (`1,402.9 cmd/s`) · DB 体积 `13.1 MiB`
- **完整 31 天全月运行 (`demo-market100-s42`)**：
  - 耗时：**`21.974 s`**（远优于 5 分钟课堂快进目标）
  - 命令数：`67,406` · 事件数：`226,790` · 自然撮合成交：`983` 笔 / `1,935` 手 / `44,732,400 u`
  - 期末守恒：总现金 `2,000,000,000 u` (守恒误差 `0`)；`FAST-202612` 核销 `7,546,000` + 作废 `144,000` = `7,690,000 IC`；`PRO-202612` 核销 `7,574,000` + 作废 `116,000` = `7,690,000 IC`
  - 核心状态摘要 (`state_digest`)：`48951a8a19f4925a368831853018890a6238506db7f2b1760e550b93e930baa6`
- **烟雾全周期运行 (`demo-smoke-42`)**：
  - 耗时：`0.009 s` · `79` 命令 / `193` 事件 · 成交 `3` 笔 / `7` 手 / `63,400 u`
  - 期末守恒：总现金 `200,000 u`；`FAST-202612` 核销 `1,000` + 作废 `6,000` = `7,000 IC`
  - `replay --verify` 与 `check` 均通过，摘要：`302ffa7135b35e53431de89ca620446dd8ec32fcd251fe38553180e97ab7880c`
