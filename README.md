# TokenX · 限期大模型推理额度交易所与量化交易系统

基于 [TokenX-Design.md](TokenX-Design.md) 实现的推理额度交易终端。支持离线市场仿真，以及在 `paper_live` 场景中用虚拟资金购买模型额度、调用已授权的兼容网关并按真实用量交割。

> **默认离线。** `make demo`、SIM、历史回放和机器人使用 Mock。资金、报价和 IC 都是课堂虚拟资产。仅在显式启动 PAPER 并确认真实调用后才会生成内容，可能消耗真实上游权益。请勿把网关密钥输入网页。

## 月末剩余额度该卖还是留

```bash
make inventory-check   # 在四个独立账本复现保留或卖出、再来或不再来，逐户核对到期结果
make market-demo       # 在浏览器走其中一条路径
```

打开 [本机模拟推理工作区](http://127.0.0.1:8010/?page=live)，用启动终端中的 `operator` 登录。填入课堂示例，释放 LIGHT 闲置额度，比价并确认 sim/A。交割后在「卖出还是保留」先试算无买盘情形，再让 WHALE 挂买单，切换 20% 和 80% 两个主观概率。当前能收回 8,500 虚拟 u，若再来任务却要花 15,000 u 补仓，分界点为 17/30。卖出必须另选手数并确认，后续任务也要单独确认。

详见 [两分钟库存决策脚本与四分支账本](docs/inventory-demo.md) 和 [试算、确认 API](docs/live.md#库存试算和转售)。课堂操作仅对本机模拟市场的 operator 开放。实际 PAPER 保留普通交易、库存试算和用户确认的转售，禁用课堂注单与快进。

## 两分钟课堂演示 · 多卖方竞价与跨模型采购

```bash
make market-check    # 临时账本 + 回环 HTTP，打印并核对整条交割链
make market-demo     # 新课堂账本，模拟 A/B，默认关闭自主报价
```

打开 [模拟推理工作区](http://127.0.0.1:8010/?page=live)，用终端中的 `operator` 登录。点「填入课堂示例」和「按当前盘口比价」。A 卖一仅 70 ticks，第二手却要 150 ticks，买齐要 22,000 u。B 两手共 20,000 u。保持 A 为操作合约，点「释放闲置额度」，再确认原来的 B 报价。系统会拒绝旧报价，展示 A 两手共 16,000 u 的新方案。确认 A 后可以核对两位卖方的收入、模拟用量和剩余持仓。

完整的偏好、预算、重新确认与交割步骤见 [两分钟逐次点击脚本](docs/market-demo.md)。`make test-market` 运行专项测试。课堂入口使用本机假网关，独立存储在 `var/market-demo/`，不加载上游认证或连接 SSH。端口冲突时可用 `make market-demo PORT=0`，按终端打印的地址打开。

已有授权网关时，可按 [PAPER 竞争市场配置](docs/market-demo.md#真实-paper-入口) 显式指定 1 至 4 个模型后运行 `make paper-market`。调用前须确认具体模型与支出。原 `make paper` 保持单卖家盘口和指定模型入口。

## 真实推理快速启动

本机已配置个人服务器 SSH 别名时，在项目根目录运行以下命令。SSH 模式在服务器上读取中转密钥，不需要复制到本机。

```bash
make test-live-local
export TOKENX_SSH_HOST=zqy-ubuntu-server
make doctor
make paper
```

打开 [本机终端](http://127.0.0.1:8000/?page=live)，用启动终端中的 `trader` 凭据登录。选择「真实推理」中的模型，输入单轮消息，检查预算、最高价和输出上限，先估算再确认。卖方已通过 C++ 订单簿挂牌，成交后才可冻结和派发。额度充足时直接使用持仓。

2026-12-21 单次验收中，`qoder/qwen3.8-flash` 返回 `TOKENX_OK`。成交 2 手共 20,000 虚拟 u，输入 66、缓存命中 0、输出 30 tokens，核销 186 IC，剩余 1,814 IC。实际上游费用未报告。详见 [接入与验收记录、一分钟演示、对账和回放](docs/live.md)。

---

## 核心特性

1. **C++20 单写确定性交易内核 (`core/`)**
   - 严格定点数整数运算（`1 虚拟元 = 1,000,000 u`、`1 手 = 1,000 IC`、`1 tick = 100 u/手`），`__int128` 防溢出校验并拦截 `MAX_SAFE_INT` 越界。
   - 双轨撮合引擎：
     - **连续竞价 (CLOB)**：`LIMIT` (`GTC`/`IOC`/`FOK`/`post_only`)、带必选保护价的 `MARKET` (`IOC`)、价格时间 FIFO 优先级、自成交防护 STP (`CANCEL_AGGRESSOR`)、原子撤改 `ReplaceOrder`。
     - **频繁批量集合竞价 (FBA)**：同户单方向约束、线性候选价扫描最小化 `(-V(p), I(p), |p - anchor|, p)`、边界档最大余数法 + `accepted_seq` 公平分配。
   - **双边复式清算账本**：账户分桶 (`cash_free / cash_order / cash_call`、`free_ic / order_ic / call_ic / used_ic / expired_ic`)、系统对手科目 (`ISSUER / CONSUMED / EXPIRED / EXTERNAL_PROVIDER`)、全局现金与 IC 守恒检验。
   - **三段式推理结算与月末到期**：`ReserveCall → MarkDispatched → SettleCall / FailCall / ReconcileCall`；到期 `T` 撤挂单、注销 `free_ic` 及未派发保留、允许已派发在途调用结算至 `used_ic`/`expired_ic`、重复回执幂等去重、超额 usage 冻结转对账。
   - 原生 CPython C++20 扩展 `tokenx._core`（进入纯 C++ 计算释放 GIL），内置 FIPS 180-4 SHA-256 `state_digest()` 与无损快照/恢复。
2. **SQLite WAL 事务日志与确定性回放 (`src/tokenx/storage/`, `src/tokenx/runtime/`)**
   - `PRAGMA foreign_keys=ON; journal_mode=WAL; synchronous=FULL`，单事务原子提交命令、全部领域事件、幂等指纹与 `outbox` 状态。
   - 离散事件虚拟时钟与 §4.2 严格优先级最小堆 (`0: 到期 → 10: 任务截止 → 11: 阶段出清 → 20: 回执 → 30: 报价冲击 → 40: 委托 → 50: 策略`)。
   - 支持全量创世校验重放 (`replay --verify`)、最新快照损坏自动回退恢复 (`check`) 与只读命令边界回看 (`/api/v1/replays`)。
3. **母单任务执行器与智能路由 (`src/tokenx/execution/`, `src/tokenx/adapters/`)**
   - 支持 `DEADLINE`、`TWAP`、`OPPORTUNISTIC`、`QUALITY_AWARE` 执行策略，严格区分采购链路 (`task → decision → child_order → trade → ledger`) 与消费链路 (`task → item → reservation → receipt`)。
   - 多档实盘深度扫描成本评估、300s 暖缓存亲和 (`KEEP_WARM_CACHE`)、5% 切换滞回、故障自动切换与 UTC 分钟级 `RPM/TPM/inflight` 限流桶。
   - P1 离线 OpenRouter 报价规范化 (`Decimal` 精确转换、重复/缺失/overrides 剔除、900s 过期检测) 与 `TPI-ALL/CODE/REASON/INPUT/OUTPUT/AGENT` 固定负载指数计算。
4. **多主体市场仿真与临期做市 (`src/tokenx/simulation/`, `src/tokenx/strategies/`)**
   - 基于 SHA-256 的独立字段确定性随机数；内置 `golden`、`smoke_market`、`task_mix`、`warm_cache`、`market100`、`classroom` 场景。
   - L/H/B/S 需求预测与供需策略、M 临期库存做市商（最后 1 小时停买、最后 10 分钟 IOC 减仓、缺参考价撤单暂停）及 6 类分层市场冲击 (`PRICE_CUT / OUTAGE / DEADLINE_RUSH / RATE_LIMIT / WHALE_SWEEP / MODEL_LAUNCH`)。
5. **零 CDN Web 交易终端与 REST/WebSocket API (`src/tokenx/api/`, `web/dist/`)**
   - 完整实现 §10.2 REST API、同源 `HttpOnly; SameSite=Strict` Cookie + CSRF + Bearer 认证、三级 RBAC (`observer / trader / operator`)、`Idempotency-Key` 冲突检测 (`409`) 与 RFC 6455 WebSocket (`cut_seq` 快照固定 + `prev_seq` 连续性 + 256批/4MiB 背压重同步)。
   - 五页离线终端：**交易台**（Canvas K 线 + 成交量 + 参考价虚线 + 累计深度 + 十档盘口/FBA 指示价 + BigInt 下单预览 + 订单钻取）、**任务中心**（一键课堂模板 + 全链路因果时间线）、**策略监控**（保守估值盈亏 + 库存轨迹 + 决策日志）、**价格指数**（TPI 曲线 + 外部端点报价）、**场景控制**（课堂一键快进 + 冲击控制台 + 守恒审计 + 只读回放）。

---

## 环境要求与快速启动

- **平台**：macOS (arm64/x86_64) 或 Linux / WSL2
- **基础工具**：C++20 编译器 (`clang++` 或 `g++`)、Python 3.9+（仅需标准库，**零第三方 pip 依赖即可离线运行**）、`make`

### 1. 构建原生 C++20 扩展并导出 OpenAPI

```bash
make bootstrap
```

### 2. 运行全部自动化测试 (T01–T26 + 性质测试 + HTTP/WS E2E + 本地假网关)

```bash
make test
```

### 3. 启动离线课堂演示 Web 终端

```bash
make demo
```

启动后终端将打印访问地址（默认 `http://127.0.0.1:8000/`）与本机随机登录凭据（`operator` / `trader` / `observer`）。打开浏览器登录即可进入默认暂停在 **2026-12-01 08:54:00** 的 `classroom` 场景，详见 [docs/demo_script.md](docs/demo_script.md)。

### 4. 命令行工具 (`tokenx`)

```bash
# 运行 smoke_market 至到期并输出状态摘要
PYTHONPATH=src python3 -m tokenx.cli run --scenario smoke_market --seed 42 --run-id demo-smoke-42 --until-expiry

# 运行完整 100 户全月 market100 仿真
PYTHONPATH=src python3 -m tokenx.cli run --scenario market100 --seed 42 --run-id demo-market100-s42 --until-expiry

# 逐命令校验重放与 SHA-256 摘要比对
PYTHONPATH=src python3 -m tokenx.cli replay --run-id demo-smoke-42 --verify

# 从快照 + WAL 恢复并执行全局资产守恒审计
PYTHONPATH=src python3 -m tokenx.cli check --run-id demo-smoke-42

# 导出规范事件流 JSONL
PYTHONPATH=src python3 -m tokenx.cli export --run-id demo-smoke-42 --format jsonl

# 运行性能基准测试 (100k CLOB + FBA 100/1k/10k + E2E WAL)
make bench
```

---

## 文档索引

- [TokenX-Design.md](TokenX-Design.md) — 原始项目设计与开发规格
- [docs/progress.md](docs/progress.md) — 里程碑完成情况、T01–T26 验收结果与实测性能报告
- [docs/decisions.md](docs/decisions.md) — 离线环境架构决策与迁移说明
- [docs/demo_script.md](docs/demo_script.md) — 五分钟课堂演示步骤与答辩三问速查
- [docs/live.md](docs/live.md) — 真实推理、配置隔离、用量核销与单次验收
- [docs/openapi.json](docs/openapi.json) — 导出的 OpenAPI 3.1 接口契约

## 已知限制与未启用扩展 (P1/P2)

- **P1 实网扩展**。PAPER 已支持非流式 OpenAI 兼容推理。在线 OpenRouter 报价轮询仍未启用。PostgreSQL 只读投影与 Parquet 导出留待扩展。
- **P2 远期扩展**：TPI 现金结算期货、保证金与强平、HJB 做市方程、跨月合约组合与分布式撮合网关未纳入现货账本。
