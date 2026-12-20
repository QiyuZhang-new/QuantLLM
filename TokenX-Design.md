# TokenX 项目设计与开发规格

**限期大模型推理额度交易所与量化交易系统**  
《当代量化交易系统的原理与实现》课程大作业 · v1.0 · 2026-12-20 · 供 Codex CLI 与项目开发者使用

> **交付目标**　启动一个能在普通笔记本上离线演示的市场。用户既可以手动交易，也可以输入“预算 6 个虚拟元，10 点前跑完 100 条代码评测”。交易 Agent 从自己的持仓、内部市场和外部按量服务中选择执行方案。观众能沿着同一个任务号看到决策、订单、成交、额度消耗、退款与到期损失，并从日志重放整个过程。

<a id="s0"></a>

## 0. 交给 Codex CLI 时从这里开始

本文是一份待实现的开发规格。仓库路径、命令、接口与测试均为交付约定。文中数值来自合成样例或设计参数，未声明已实现的性能、实盘收益或真实市场成交。

**建议将本文件放到目标仓库的 `docs/TokenX-Design.md`，从仓库根目录启动 Codex CLI。** 第一次可以直接粘贴下列指令。后续每轮按文末的里程碑推进，避免一次生成整个项目后才开始联调。

```text
先读仓库已有 AGENTS.md 和 docs/TokenX-Design.md 的第 0、1、2、3、4、5、6、13、14 节。
检查已有代码与未提交变更，保留用户已有工作。按第 14 节从第一个缺失里程碑开始实际实现。
第一轮做 M0 和 M1，完成后运行对应测试，输出文件清单、命令、实测结果及遗留问题。
保持一个负责写账的交易内核。先让最小命令行场景产生可复核的成交与余额。
不接入真实资金，不要求 API Key，不创建付费资源，不依赖前端假数据通过验收。
每轮更新 docs/progress.md，记录完成的验收编号、失败项、复现命令与下一个里程碑。
如果实现需要偏离规格，在 docs/decisions.md 写清原因、受影响接口、迁移办法与新增测试。
```

### 0.1 阅读导航

**规格索引**　[产品边界](#s1) · [工程架构](#s2) · [合约与配置](#s3) · [事件内核](#s4) · [撮合](#s5) · [清算](#s6) · [任务与推理](#s7) · [仿真和策略](#s8) · [行情与指数](#s9) · [接口](#s10) · [恢复与部署](#s11) · [交易终端](#s12) · [验收](#s13) · [开发计划](#s14) · [样例与清单](#s15)

| 你要实现的内容 | 先读 | 对应验收 |
|---|---|---|
| 第一次跑通系统、控制范围 | §1–§3、§14 | M0 |
| C++ 交易所、清算和回放 | §3–§6、§11 | M1–M3 |
| 任务采购、推理消费和模型选择 | §6–§7 | M4 |
| 仿真、量化策略、冲击场景 | §4、§8 | M5 |
| 外部参考行情、K 线和指数 | §9 | M5、M7 |
| HTTP、WebSocket、数据库和启动 | §10–§11 | M2、M6 |
| 交易终端、课堂展示 | §12 | M6–M8 |
| 回归测试、性能、交付 | §13–§15 | 所有阶段 |

规则优先级从高到低为资产守恒及权限边界、时间与交易规则、协议字段、演示配置、可选扩展。若发现冲突，先补一个能复现冲突的测试，再按高优先级规则修正。**P0 构成离线可交付版本，P1 提升真实性，P2 单列为扩展。**

<a id="s1"></a>

## 1. 产品边界与使用流程

### 1.1 一个市场、两种资产、三条采购路径

平台向企业内部团队发放按模型版本和到期日区分的推理额度。额度可以部分消费、拆分转售，转售后保持原到期时间。额度单位称为 IC（Inference Credit）。同一合约内 IC 可互换，不同合约分簿交易。另有独立的虚拟现金账户，承担交易结算和任务预算。

| 路径 | 触发条件 | 交付与成本 |
|---|---|---|
| 预采购集合竞价 FBA | 任务能等到下一轮统一出清 | 在一个价格上批量撮合，成交后获得现有 IC |
| 实时连续竞价 CLOB | 有当前需求或库存需要调整 | 在限价以内逐档成交，可能只有部分数量 |
| 外部按量补购 | 预计来不及在内部买齐，且策略允许、服务可用、预算充足 | 直接为该请求付费，不增加可交易 IC，不写入内部成交行情 |

先检查自有额度，再考虑三条采购路径。外部按量价只在相同服务、有容量、用户有使用权时构成有效的替代成本。它可以指导报价与提示异常，不设为全市场硬性最高价。月度余额代表可用预算，调用速率由买方自己的限流桶决定，不随持仓自动变大。

### 1.2 必须跑通的用户故事

| 编号 | 操作 | 看得见的结果 |
|---|---|---|
| U1 手动交易 | 轻度用户挂卖 5 手，另一用户立即买 2 手，随后卖方撤单 | 逐笔成交、双方余额、冻结与解冻能对上 |
| U2 托管采购 | 选择模型、最低质量、预算和截止时间，提交任务 | 母单拆成限价子单，采购、消费、剩余额度和最终账单可追溯 |
| U3 量化交易 | 用户开启临期做市或库存管理 | 报价随持仓、盘口、时间变化，能看到每次改价原因 |
| U4 市场冲击 | 讲解者模拟降价、断供、限流、集中需求 | 同屏看到参考价、内盘响应、任务重规划和风控记录 |
| U5 到期与复盘 | 加速到月末，再载入同一运行日志 | 挂单解除、旧余额注销、在途调用结账，最终状态摘要一致 |

### 1.3 范围与取舍

- **P0**　两个合约、全额现货、零手续费、双轨撮合、虚拟资金、任务订单、模拟推理、三类需求用户、临期做市、可复现事件注入、完整交易终端、日志恢复与离线回放。默认单机单市场，支持浏览器多观察者。
- **P1**　OpenRouter 只读采集与多口径 TPI、自托管模型网关、FreeInference 轨迹适配、切换成本和质量门槛、更多执行算法、可选 PostgreSQL 查询投影及 Parquet 导出。P0 已预留这些适配接口和对应的离线样例。
- **P2**　TPI 现金结算期货、保证金和强平、复杂做市方程、跨月合约组合、分布式网关。不要为这些功能提前改写现货账本。
- 所有价格、持仓与订单属于课程沙盒。禁止连接证券账户、真实资金、个人订阅转卖或共享密钥。即便启用真实推理，也只调用已授权的自托管服务，默认不执行模型返回的代码。

### 1.4 产品成功标准

开发者克隆仓库后，安装依赖即可断网运行默认场景。一次启动就能看到真实经过内核的盘口、成交、任务与持仓变化。没有买卖交叉时，界面应如实显示无成交。可以用一个固定种子和一份日志定位“为什么这笔采购花了这么多钱”。最终验收关注交易正确性、可交互性、故障恢复和复现能力，无需训练模型或组织论文式消融实验。

<a id="s2"></a>

## 2. 技术选型与仓库结构

### 2.1 默认实现

| 层 | 技术 | 职责与边界 |
|---|---|---|
| 交易内核 | C++20、CMake、pybind11、CTest | 账户、订单簿、撮合、清算、额度保留、任务预算、到期、命令去重。使用整数，单写者 |
| 编排和策略 | Python 3.12、Pydantic、pytest | 虚拟时钟、输入排序、策略、任务拆分、模拟供应商、数据适配。通过公开命令修改账户 |
| API | FastAPI、Uvicorn、WebSocket | 鉴权、校验、请求排队、只读快照、增量广播。单 worker，避免启动多个独立内核 |
| 持久化 | SQLite WAL 本地事件日志，P1 PostgreSQL 与 Parquet | 本地提交记录是恢复依据。派生数据库与行情文件可重建 |
| Web | React、TypeScript、Vite、Lightweight Charts、ECharts | K 线、深度、交易面板、任务追溯、可交互场景与回放 |
| 测试 | CTest、pytest、Hypothesis、Vitest、Playwright | 内核单测、状态机性质测试、接口契约和完整浏览器流程 |

**取舍**　默认将 Python 宿主与 C++ 扩展放在同一进程，减少序列化、分布式锁和运维工作。一个专用线程独占 C++ 状态。行情查询读已提交的不可变投影。外部 HTTP、磁盘、策略和推理不会在撮合函数内运行。采用 SQLite 让课堂演示免装数据库服务器。需要多人查询时开启 PostgreSQL 投影，禁止双主写账。

### 2.2 数据流与依赖方向

```mermaid
flowchart TD
    UI["交易终端"] --> GW["HTTP 与权限校验"]
    GW --> SEQ["命令队列与仿真时钟"]
    SRC["脚本、外部报价和推理回执"] --> SEQ
    BOT["策略与任务执行器"] --> SEQ
    SEQ --> CORE["C++ 单写内核"]
    CORE --> COM["日志事务提交"]
    COM --> VIEW["只读投影与行情计算"]
    VIEW --> BOT
    VIEW --> WS["快照与增量推送"]
    WS --> UI
    COM --> REC["回放与恢复"]
    REC --> CORE
```

图中的恢复路径仅在独立回放实例或启动恢复期使用。运行时禁止将成交事件重新解释为下单命令。前端和策略永远只读已提交状态。

### 2.3 建议目录与模块所有权

```text
TokenX/
  CMakeLists.txt                    C++ 构建、CTest、sanitizer 开关
  pyproject.toml                    Python 包与原生扩展构建
  uv.lock                           Python 依赖锁
  Makefile                          统一开发入口
  .env.example                      仅示例，无密钥
  configs/
    default.yaml                    交易规则、时区和默认策略参数
    contracts.yaml                  模型版本、费率与到期日
    scenarios/                      golden、smoke_market、market100、classroom
  core/
    include/tokenx/
      types.hpp                     Money、Credits、Tick、强类型 ID
      commands.hpp                  核心命令与返回类型
      events.hpp                    事件、拒单码、字段版本
      engine.hpp                    apply、snapshot、restore、state_digest
      book.hpp                      价位、订单与索引
      matching.hpp                  continuous、auction
      ledger.hpp                    分录与余额桶
      risk.hpp                      信用、价格、数量、速率
      task.hpp                      预算、保留、结算和终止
    src/                            各头文件对应的实现
    bindings/module.cpp             pybind11 唯一绑定层
    tests/                          整数、订单簿、账本、竞价、到期单测
  src/tokenx/
    runtime/                        clock、sequencer、writer、replay、snapshot
    schemas/                        请求、响应、命令与事件的版本化定义
    adapters/                       openrouter、trace、mock、local_model
    simulation/                     用户生成器、负载、冲击、可重复随机数
    strategies/                     预测、库存、报价、替代决策、限额
    execution/                      planner、scheduler、router、meter
    data/                           quotes、index、bars、projections
    storage/                        journal、迁移、投影、归档
    api/                            REST、WebSocket、权限、静态文件
    cli.py                          run、replay、check、bench、export
  web/
    src/                            pages、widgets、store、generated、utils
    package.json
    package-lock.json
  fixtures/                         小型脱网报价、任务、命令与期望结果
  tests/                            contract、integration、property、e2e、bench
  scripts/                          初始化、演示、检查脚本
  docs/                             规格、OpenAPI、进度、决策与答辩指南
  var/                              运行数据、日志、快照，加入忽略列表
```

代码依赖方向固定为 `types → ledger/book → engine → bindings → runtime → api`，此处箭头表示先实现的底层能力向上层提供服务。策略仅依赖不可变视图和意图类型。用 Pydantic 导出 OpenAPI 与 JSON Schema，生成前端类型。用同一组 golden 文件验证 C++ 编解码和 Python DTO，避免手写三份枚举各自演化。

<a id="s3"></a>

## 3. 统一单位、合约与数据对象

### 3.1 定点数约定

| 字段 | 类型与单位 | 约定 |
|---|---|---|
| `ts_ms`、`expiry_ms` | int64，UTC Unix 毫秒 | 配置及展示用 Asia/Shanghai。输入时间必须含时区 |
| `seq`、`cmd_seq` | 正 int64，运行内单调 | 前者标识一个已提交事件，后者标识一次有序命令。首值均为 1 |
| `cash_*_u`、`amount_u` | int64，微元 u | 1 虚拟元 = 1,000,000 u。金额传输和存储不使用浮点数 |
| `price_ticks`、`px_ticks` | 正整数，跳 | 每手每跳 `tick_size_u=100` 微元。前者为订单限价或保护价，后者为成交价 |
| `qty_lots`、`leaves_lots` | 正整数手、非负剩余手 | 每手 `lot_ic=1000` IC。只能按整手交易，可按 1 IC 消费 |
| `uncached`、`cached`、`output` | 非负整数 Token | 普通输入、缓存读取、全部计费输出互斥。供应商报告的总输入可能包含缓存 |
| `quality_bps`、`*_bps` | 0–10000 的整数 | 10000 表示 100%。质量分是按任务类别配置的仿真估计 |
| `run_id`、实体 ID | ASCII 字符串 | 所有查询、唯一键、幂等和权限都以运行隔离 |

所有乘法、加总和取整先用宽整数检查，超界拒绝整条命令。Linux 上 C++ 可用 `__int128`，Python 用 `int`。对外协议里限制单个数绝对值不超过 `9_007_199_254_740_991`，超界返回 `NUMERIC_OVERFLOW`，前端计算中间积用 BigInt。指数等带小数的展示字段按定长十进制字符串传递。每次请求仅在总量上向上取整一次。

```python
def ceil_div(a: int, b: int) -> int:
    assert a >= 0 and b > 0
    return (a + b - 1) // b

def notional_u(px_ticks, qty_lots):
    return px_ticks * qty_lots * 100

def metered_ic(uncached, cached, output):
    return ceil_div(10 * uncached + cached + 40 * output, 10)
```

例如，买入 3 手 @98 需要冻结 29,400 u。普通输入 500、缓存输入 1000、输出 100 的请求消耗 1000 IC。若只消耗 620 IC，余额 380 IC 不能单独出售，可与同合约剩余额度合并。

### 3.2 开箱配置

以下 YAML 作为 `configs/default.yaml` 的最小可用起点。其他合约与场景文件覆盖同名设置时，按 ID 合并对象，整段替换数组，拒绝重复 ID 和未知字段。启动后固化解析结果、版本和摘要。

```yaml
schema_version: 1
scenario: market100
seed: 42
timezone: Asia/Shanghai
start: "2026-12-01T00:00:00+08:00"
expiry: "2027-01-01T00:00:00+08:00"
market_mode: HYBRID
auction:
  daily_open: "08:55:00"
  daily_close: "09:00:00"
  fba_only_interval_ms: 300000
lot_ic: 1000
tick_size_u: 100
fee_bps: 0
risk:
  max_qty_lots: 100
  max_open_orders_per_account: 64
  max_price_ticks: 100000
  max_pending_commands: 8192
  max_commands_per_second: 50
  max_reservations_per_account: 16
rate:
  rpm: 60
  tpm: 120000
  max_inflight: 4
instruments:
  - {id: FAST-202612, model: fast-v1, ref_ticks: 100, quality_code_bps: 8000}
  - {id: PRO-202612, model: pro-v1, ref_ticks: 400, quality_code_bps: 9400}
sources:
  quote: fixture
  inference: mock
  live_enabled: false
storage:
  journal: var/runs
  snapshot_every_commands: 10000
```

- 合约有效期 `[start_ms,expiry_ms)`，本例为 `[1796054400000,1798732800000)`。合约发行后不能换底层模型版本、修改换算比例或延长有效期。另开月份必须用新 ID。P0 仅运行一周期。
- 合约还隐含固定计费版本 `meter-v1` 和内部服务等级 `STANDARD`。FAST、PRO 分别表示两个假想版本，真实节点需显式绑定，不能用低能力模型核销高能力合约。
- 费率固定为零，非零配置应在启动时报错，直至完整实现手续费冻结与分录。每手价格界限 `[1,100000]` 是输入保护，不等于外部参考价。交易命令限速按账户、仿真秒计数，优先保留撤单、到期和系统回执通道。
- 默认从本地配置注入模拟用户与发行额。运行中管理员不能随意改余额。订阅成本可作为独立统计字段 `subscription_cost_u`，预分配的 IC 对应初始禀赋，不从模拟交易现金再次扣月费。

### 3.3 核心对象

| 对象 | 最少字段 | 唯一性及关联 |
|---|---|---|
| Instrument | id, model, meter_version, start_ms, expiry_ms, lot_ic, tick_size_u, status, phase, ref_ticks | 生命周期 `PENDING → ACTIVE → EXPIRED`，暂停标记独立 |
| Account | account_id, role, cash_free_u, cash_order_u, cash_call_u, active | 一个运行内同一账户一份现金 |
| Position | account_id, instrument_id, free_ic, order_ic, call_ic, used_ic, expired_ic | 交易、调用、过期分桶，已用与作废是累计量 |
| Order | order_id, client_order_id, account_id, instrument_id, side, type, tif, post_only, price_ticks, qty_lots, filled_lots, cancelled_lots, leaves_lots, accepted_seq, status, task_id?, decision_id? | 订单号不可重用，终态仍能查询 |
| Trade | trade_id, instrument_id, buy_order_id, sell_order_id, px_ticks, qty_lots, turnover_u, aggressor, auction_id?, ts_ms, seq | 一笔成交一条事实。买、卖回报共享 trade_id |
| Task | task_id, account_id, budget_u, spent_u, committed_u, deadline_ms, target_count, completed_count, state, policy, model_constraints | 母单能关联多张子单与多次独立调用 |
| Reservation | reservation_id, task_id, item_id, attempt, source, instrument_id?, endpoint_id, reserved_ic, reserved_u, expires_at_ms, state | 同一任务项最多一个未决尝试 |
| Decision | decision_id, strategy_id, observed_seq, reason_code, features, intent_ids | 只记录特征和决策，不记录模型私有推理或密钥 |
| JournalEntry | run_id, cmd_seq, seq, posting_id, owner, asset, bucket, delta, reason, ref_id | `asset` 为 CASH 或指定合约 IC，每一组分录按资产求和为零 |

`order_id`、`trade_id` 等由内核按运行内顺序分配，例如 `o-00000001`。外部请求用 `client_order_id` 追踪。禁止将系统时间、进程 ID 或随机 UUID 用作撮合优先级。§6 定义已成交、已消费、过期的记账口径。

<a id="s4"></a>

## 4. 时间、事件与确定性内核

### 4.1 三个运行模式

| 模式 | 输入与时钟 | 副作用 |
|---|---|---|
| `SIM` | 合成或录制的工作负载、离散事件虚拟时钟 | 可手动交易和注入事件，推理只使用 mock |
| `PAPER` | 新建与当前日期匹配的合约，实时时钟，可接外部只读报价 | 资产仍为虚拟。只有单独启用的自托管适配器可发起真实推理 |
| `REPLAY` | 读取指定 run 的已提交命令和完整外部回执 | 独立只读实例，不重新执行策略、不向外发请求、不追加原日志 |

回测策略变更用 `SIM` 创建新运行，仅复用场景初值、任务到达、外部快照和干预事件，生成新的策略命令。不可把历史成交或旧策略委托与新决策同时灌入。三种模式复用同一撮合内核。PAPER 若系统时间超出默认合约期限，必须根据运行月份生成 ID 和有效期，不能把过期的 202612 合约重新激活。

### 4.2 调度规则和日历

Python 宿主使用最小堆，键为 `(ts_ms, priority, ingress_seq)`。一个 sequencer 统一编号，外部同时到达以服务端接收顺序为准。每次先取最早时间，再处理该时刻已有项目。处理过程中不能逆向插入更高优先级的同刻项目，衍生命令安排在下一毫秒或更晚。核心命令内产生的分录与事件属于同一原子提交。

| 优先级 | 同一时刻先后顺序 |
|---:|---|
| 0 | 合约到期、运行终止边界。到期覆盖该合约当刻的竞价出清 |
| 10 | 任务截止，撤销该任务所有 BATCH 与 GTC 余单，拒绝迟到子单。恰逢出清的截止任务不参与该轮 |
| 11 | 合约阶段切换与出清，按合约 ID 处理，之后更新费率窗口 |
| 20 | 供应商结果、明示失败 |
| 21 | 未收到结果的调用超时，已完成的 timer 跳过 |
| 30 | 外部行情、场景冲击与恢复。定时恢复按冲击 ID 生效 |
| 40 | 用户和策略命令、取消和新单。按 ingress_seq 严格排序，不全局提升撤单优先级 |
| 50 | 新任务到达、策略唤醒、模拟负载计划。意图回到下一轮队列 |

- HYBRID 每日 `[08:55,09:00)` 为 FBA。08:55 原子撤销本合约 CLOB 遗留挂单并解冻，原因 `PHASE_CHANGE`。09:00 先出清旧批次再开启 CLOB。09:00 整到达的新单按连续阶段规则处理。避免在两个簿同时占用资金。
- `FBA_ONLY` 从合约开始每 300,000 ms 出清一次。最后一轮若恰逢到期则只撤单，界面提前显示最后可成交批次。`CLOB_ONLY` 全程连续交易。市场模式在运行创建时固定，切换模式创建新 run。阶段内的 GTC 最晚只存续至阶段退出、任务截止或合约到期三者中最早时刻。
- `pause` 停止时钟推进，允许在当前时间入队人工订单，明确点击单步或恢复后才执行。`step` 执行一条已排序输入及其全部原子事件。`seek_forward` 依次处理目标时间前所有事件，禁止直接覆盖时钟跳过成交。向后定位只能进入 REPLAY。
- 策略在同一触发点看到同一已提交快照，输出按 `actor_id、intent_index` 排列再施加模拟延迟。禁止遍历无序容器决定成交或事件输出顺序。控制 UI 播放速度只修改墙钟等待，不改变以上排序。

### 4.3 C++ / Python 交界

```cpp
struct CommandEnvelope {
    std::int64_t cmd_seq, ts_ms;
    std::string run_id, command_id, actor_id;
    Command payload;  // std::variant，禁止未校验的任意字典进入撮合路径
};
struct ApplyResult {
    bool accepted;
    std::string code;
    std::vector<Event> events;
};
class Engine {
public:
    ApplyResult apply(const CommandEnvelope& cmd);
    Snapshot snapshot() const;
    void restore(const Snapshot& state);
    std::string state_digest() const;
};
```

- `Engine.apply` 只允许 writer 调用。参数进入 C++ 前校验 Schema，在内核再次校验所有经济约束。pybind11 先将 Python 对象转成值类型，进入纯 C++ 计算时可释放 GIL，返回后再转换结果。禁止长期向 Python 暴露内部节点指针。
- 每个命令形成零或一组成功业务变更，业务拒绝至少输出一个 `CommandRejected` 事件及原始请求号。拒绝不得改变资产、订单或簿状态，可推进日志序号和限流计数。内部不变量失败属于致命故障，暂停该运行，禁止当成普通拒单继续处理。
- 普通命令执行前完成所有可预见检查。涉及多个账户的变更先构造 `MutationPlan`，含价格、订单余量、分录和最终桶值，整组通过后应用。计划可用 touched-key 覆盖表避免复制全市场。计划失败丢弃临时结果。
- Python worker 仅在内核成功执行且本地日志事务提交后应答并更新视图。若内存已更新但落盘失败，隔离实例并从最后提交点恢复，不能继续发布未持久化状态。§11 给出恢复流程。

### 4.4 核心命令与事件映射

| 命令 | 允许来源 | 主要事件 |
|---|---|---|
| `InitRun / IssueQuota` | 初始化器 | `RunInitialized, AccountFunded, QuotaIssued` |
| `OpenAuction / ClearAuction / ExpireInstrument` | 日历 | `PhaseChanged, AuctionCleared, InstrumentExpired, CreditExpired` |
| `PlaceOrder / CancelOrder / ReplaceOrder` | 用户、策略 | `OrderAccepted, OrderCancelled, TradeExecuted, OrderUpdated, BookDelta` |
| `CreateTask / StopTask / SetPlan` | 用户、任务执行器 | `TaskCreated, PlanSelected, TaskUpdated` |
| `ReserveCall / MarkDispatched / SettleCall / FailCall` | 受信任调用执行器 | `CallReserved, CallDispatched, CallSettled, CallReleased, ReconciliationNeeded` |
| `ApplyQuote / ApplyShock / EndShock` | 行情适配器、场景控制器 | `QuoteUpdated, ShockStarted, ShockEnded, EndpointChanged` |
| `RecordDecision / SetStrategy` | 策略运行器、用户 | `DecisionRecorded, StrategyChanged` |
| 各类资产变化或业务拒绝 | 内核 | `LedgerPosted, BalanceChanged, CommandRejected` |

每个事件分配连续 `seq`。每个命令先发业务事实，再发有序账本变化和最终状态快照增量，最后发盘口变化。同一类型按确定的实体顺序输出。只在整组提交之后发通知，不允许观察到一笔成交的一半。


### 4.5 策略与内核的最小接口

策略无需拿到 Engine、数据库连接或事件队列。调度器在已提交水位构建不可变 View，提供本人余额、可见盘口、已挂订单、活动任务和当时可见的外部报价。以下示意 Python 边界，投产时用同名 Pydantic 或冻结 dataclass 实现，数量和价格遵循 §3。

```python
from dataclasses import dataclass
from typing import Literal, Protocol

@dataclass(frozen=True)
class Level:
    price_ticks: int
    qty_lots: int

@dataclass(frozen=True)
class View:
    ts_ms: int
    asof_seq: int
    account_id: str
    instrument_id: str
    phase: Literal["CLOB", "FBA", "EXPIRED"]
    cash_free_u: int
    free_ic: int
    ref_ticks: int | None
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]

@dataclass(frozen=True)
class Intent:
    action: Literal["PLACE", "CANCEL", "REPLACE", "WAIT"]
    reason_code: str
    observed_seq: int
    order_id: str | None = None
    side: Literal["BUY", "SELL"] | None = None
    price_ticks: int | None = None
    qty_lots: int | None = None
    tif: Literal["GTC", "BATCH", "IOC", "FOK"] | None = None
    post_only: bool = False
    task_id: str | None = None
    plan_version: int | None = None

class Strategy(Protocol):
    def on_event(self, view: View, event: dict) -> list[Intent]: ...
    def dump_state(self) -> dict: ...
    def load_state(self, state: dict) -> None: ...
```

实现时扩展 View 的订单、任务、会话缓存和风险视图，做市视图剔除本人挂单。策略只生成限价委托，手动 MARKET 走独立的 §10 请求。WAIT 仅记录原因和下次唤醒时刻。宿主为每个意图附加 `(strategy_id,observed_seq,intent_index)` 唯一标识，映射至 command_id 并保存触发参数。若同水位触发多个回调，intent_index 在该策略和水位内连续累加。旧视图意图抵达时必须重新校验余额、阶段和计划版本。策略抛错仅停用该实例，撤其余单并记录错误，其他用户与到期清算继续运行。

<a id="s5"></a>

## 5. 订单管理和双轨撮合

### 5.1 数据结构与下单契约

每份合约一套 `Book`。买侧 `std::map<Price,Level,std::greater<Price>>`，卖侧升序。每档维护 `total_lots` 与 `std::list<OrderId>`，订单实体保存在按 ID 查询的表内。索引 `order_id → side, level_iterator, queue_iterator` 只保存活跃单，撤单或完全成交后立即清除。另建 `account_id → active_order_ids` 及 `task_id → child_order_ids`，批量撤单按 accepted_seq 排序。恢复期从价位和序号重建迭代器，禁止序列化指针。

有序树插入新价位成本 O(log L)，最优档取 begin，已知队列位置时摘除节点为常数操作，哈希检索为平均常数。L 为价格档数。先实现这版并压测，若出现瓶颈再考虑价格数组和非空位图。

| 阶段 | 类型 | 有效期 tif | 处理 |
|---|---|---|---|
| CLOB | LIMIT | GTC | 在限价内成交，余量排队 |
| CLOB | LIMIT | IOC | 在限价内立即成交，撤销余量 |
| CLOB | LIMIT | FOK | 按真实队列预演，可一次全部成交才提交 |
| CLOB | LIMIT | GTC + `post_only=true` | 会立即成交则整单拒绝 |
| CLOB | MARKET | IOC | 必带保护价，按可执行对手价逐档成交，超限即停 |
| FBA | LIMIT | BATCH | 只参加当前批次，未分配部分自动撤销 |

买方 `price_ticks` 表示每手最高可付价格，卖方表示最低接受价格。禁用裸空、隐式无穷大保护价、零手、负数、超过最大值及未支持的字段组合。请求中的账户必须等于已授权账户。子单还要校验属于有效母单、计划版本未失效、币种和合约一致。报价有效和成交可用是两件事，端点故障不自动使合约失效。

**状态机**　拒单形成独立 `REJECTED` 回执，不进簿。受理后 `OPEN → PARTIALLY_FILLED → FILLED`，未成交余量被取消则终态 `CANCELLED`，保留累计成交。到期解挂可用 `CANCELLED + EXPIRED` 原因区分。每张已受理订单始终满足 `qty_lots = filled_lots + cancelled_lots + leaves_lots`。终态剩余量为零。价格和原委托量不可被历史覆盖。

### 5.2 连续竞价 CLOB

```text
submit(order):
  validate_owner_phase_size_type_limits(order)
  if post_only and crosses_best_opposite(order): reject POST_ONLY_CROSS
  plan = stage_full_hold(order)
  for each eligible opposite price from best to worst:
      for each resting order at that level in FIFO:
          if incoming remainder == 0: break both loops
          if resting.owner == incoming.owner: stop scanning, mark STP
          fill = min(resting remainder, incoming remainder)
          plan.trade(resting.price, fill, resting.id, incoming.id)
          plan.settle_and_update_both_orders()
  if FOK and any remainder: abandon plan, reject FOK_UNFILLED
  if remainder and GTC and no STP: plan.enqueue_at_tail()
  else if remainder: plan.cancel_remainder_and_unlock()
  validate_deltas_and_commit(plan)
```

1. 仅当买限价不低于卖价才可成交。成交价为**簿中原有订单价格**，不得以新单保护价统一成交。不同档位分别生成 Trade。
2. 自成交防护 STP 采用 `CANCEL_AGGRESSOR`。遇到本人对手单时原挂单保留，停止扫描并撤销新单余量。此前与他人的合法成交保留。FOK 的整张计划失败则此前试撮全部丢弃。
3. FOK、POST_ONLY、余额不足等拒绝都不能留下临时冻结。无对手盘的受保护 MARKET 或 IOC 可以受理后零成交撤单，原因 `NO_LIQUIDITY`。末档超出限价使用 `PRICE_LIMIT`。
4. 撤单必须校验所有者和运行。已终态订单返回 `ORDER_TERMINAL` 及最后快照，不重复解冻。改价或改量使用 `ReplaceOrder(old_id,new_order)`，同一原子计划内模拟撤旧并重新校验，新单校验失败则旧单原位不动。新单成功时使用新 ID、重新排队，不继承时间优先级。新数量表示新挂量。
5. 每一档撮合后删除余量为零的节点和空价位。向前端发送最终价位的绝对量，不广播处理中间的交叉盘口。每次命令结束校验无空档、无负数、索引完整以及 CLOB 最优买价严格低于最优卖价。

### 5.3 频繁批量集合竞价 FBA

同一批次每个账户对同一合约只能在一个方向有活跃单。允许多笔同向限价单。撤完原方向后可以改为另一方向。FBA 内允许盘口交叉，禁止提前记成交。批次 ID 由合约和起止时间确定。所有提交与撤销必须在出清前由 sequencer 排入该批次。

**选价**　取所有有效委托的不同限价作为候选集。对每个候选价 p 计算累计买量 D、卖量 S、可成交量 V 与不平衡量 I。

```text
D(p) = sum(buy.qty  where buy.limit  >= p)
S(p) = sum(sell.qty where sell.limit <= p)
V(p) = min(D(p), S(p))
I(p) = abs(D(p) - S(p))
key(p) = (-V(p), I(p), abs(p - anchor), p)
```

按 key 字典序取最小。锚价采用开批时最近一次内部成交价，缺失用开批参考价，仍缺失用两侧最优报价中点向下取整并存档。无候选或最大量为零时 `price=null, qty_lots=0`，撤单释放，不更新收盘价。实现用合并后的升序价位扫描，初始 D 为总买量，S 为零。每到 p 先加该档卖量，评估后再减该档买量。计算量随档数线性增长。

**分配**　所有成交统一按出清价。买方从高到低、卖方从低到高，分别分配 V 手。可全部覆盖的档位全额分配。在分界档，剩余 r 手、同档总量 Q，分给订单 i 的初始数量为 `floor(r × q_i / Q)`。剩余整数手按 `(r × q_i) mod Q` 从大到小补一手，同余数按 accepted_seq 从小到大。双方各自分配后再按价格优先、同档时间优先配对产生逐笔成交。批次仅一次提交，完成后撤销全部未分配余单并释放多冻资金。

**验收例**　买方下 `10×1、9×2、8×2`，卖方下 `6×1、7×1、8×2、9×2`，写法为“价格 × 手数”。按 8 出清 4 手，第三笔买单成交 1 手，未成交 1 手自动取消。若同一边分界档三笔为 5、3、2 手，分配 6 手，结果为 3、2、1。验收不以订单输入顺序偶然决定比率。

<a id="s6"></a>

## 6. 清算、风险和到期处理

### 6.1 账户分桶和守恒

现金总额 `cash_total_u = cash_free_u + cash_order_u + cash_call_u`。每份合约可自由使用、卖出冻结、推理保留分别记 `free_ic, order_ic, call_ic`。账户之外还有 `ISSUER、CONSUMED、EXPIRED、EXTERNAL_PROVIDER` 系统科目。每次内部成交同时改变现金和 IC 的归属。每条分录记录变更前、增量、变更后及来源引用。用户各桶必须非负。

```text
按合约，issued_ic = Σ(free_ic + order_ic + call_ic + used_ic + expired_ic)
按运行，initial_cash_u = Σ(cash_free_u + cash_order_u + cash_call_u) + supplier_paid_u
按任务，0 <= spent_u + committed_u <= budget_u
按买单，held_u = leaves_lots × limit_ticks × tick_size_u
按卖单，held_ic = leaves_lots × lot_ic
```

这里假设启动后无充值、零手续费。若使用系统对手科目做双向分录，`used_ic、expired_ic、supplier_paid_u` 是系统科目的分类汇总，统计时不能再次叠加对应系统余额。每次提交检查触及对象，测试或严格模式再定时全量扫描。

### 6.2 冻结与即时交割

设本次成交 n 手，买单限价 b，成交价 p。令 `H=n×b×tick_size_u`、`F=n×p×tick_size_u`、`Q=n×lot_ic`。

| 操作 | 资金变化 | 额度变化 |
|---|---|---|
| 受理买单 | 买方 free 减整单保护金额，order 加同额 | 无 |
| 受理卖单 | 无 | 卖方 free 减整单 IC，order 加同额 |
| 成交 | 买方 order 减 H，free 加 H−F。卖方 free 加 F | 卖方 order 减 Q，买方 free 加 Q |
| 撤单 | 买方 order 退回剩余手数的限价保证额 | 卖方 order 退回未成交 IC |
| 内部调用预留 | 无 | 本人 free 转入 call |
| 内部调用结算 | 不再次扣现金 | call 全部解除，实耗进入 used，余量退回 free 或到期归入 expired |
| 外部按量调用 | 本人 free 转入 call，实际结算时转入供应商科目并退差价 | 不发行或核销内部 IC |

**手算回归**　卖一 2 手 @96，卖二 3 手 @99。买方初始 80,000 u，挂 6 手 @100 GTC。先冻 60,000 u，随后支付 19,200 + 29,700 = 48,900 u，价格改善返还 1,100 u。持仓增加 5,000 IC，剩 1 手冻结 10,000 u，可用 21,100 u。撤余后可用 31,100 u。此例必须验证两笔成交的价格、次序及每桶余额。

### 6.3 订单、任务与调用之间的竞争

- 订单与推理只允许占用 `free_ic`。同一毫秒“挂卖 8 手”和“保留 3000 IC”竞争 10,000 IC，以命令顺序决定谁先成功。后者失败时必须显式撤单后重试，禁止隐式借用冻结额。
- 任务的 `committed_u` 是该任务子单和外部调用尚未结算的冻结额汇总。只作为预算约束，不能再次冻结账户资金。初始预算无需全额锁钱，多个任务之间以实际冻结先后为准，资金不足应返回可解释的等待状态。
- 内部子单受理时增加 committed，成交时按 H 减 committed、按 F 增 spent。撤余释放剩余 committed。外部调用按报价上限冻结，最终以实际金额入 spent。已有库存的机会成本用于选路并单列展示，不进入本次现金预算。任务买入的余料仍属该账户，转售收入单列，不回补本次预算。
- 买入到账进入公共 free 桶。任务执行器按最早截止时间、task_id 顺序争取 `ReserveCall`。已成交不等于已保留，若被其他命令先使用，任务必须重新规划。可在 P1 支持同一原子提交内的“成交后立即预留”，届时补充跨任务竞争用例。

### 6.4 到期与在途调用

1. `ts_ms >= expiry_ms` 时该合约优先进入 EXPIRED，禁止新单、新内部调用和新批次。按订单号稳定次序撤余，先解冻卖单和买单，再将所有 free_ic 转入 expired_ic。任务停止使用旧版合约。区分合约到期、任务截止和运行结束三个时刻。只有运行和任务都仍有效时，才可用剩余预算改走外部。P0 默认运行结束时间与两份合约到期时间相同，T 起拒绝一切新采购和新派发，只允许撤余、排空与对账。
2. 已预留但尚未发出的内部调用立即释放到作废桶，拒绝随后的派发。已确认派发的调用继续占用 call_ic，仍由原合约结算。成功回执将实耗转入 used，剩余转入 expired。禁止将任何退款滚入下个月。
3. 明确未执行的失败释放所有预留。T 后解除的内部额度一律转作废桶。已发出但结果未知的调用保持冻结，进入 `PENDING_RECONCILIATION`，等可信回执或操作员有审计记录的处理结果。禁止超时即解冻、自动重试造成重复消费。离线 mock 必须确定地产生终态。
4. 到期后继续处理未决回执与账本核对，允许 `call_ic > 0` 暂存，最终验收要求全部为零或显式列出未决项。仅月末快进到 T 不能把仍在途的请求抹掉。已结账的重复回执返回原结果，不重复写账。

### 6.5 风控清单

| 时点 | 检查 | 拒绝或处置 |
|---|---|---|
| 入口 | 账户权限、请求大小、幂等指纹、运行是否可写 | `FORBIDDEN / IDEMPOTENCY_CONFLICT / READ_ONLY` |
| 受理前 | 合约状态、交易阶段、价格跳动、数量、类型、单户挂单数 | `EXPIRED / WRONG_PHASE / BAD_TICK / BAD_QTY / BAD_TIF / OPEN_ORDER_LIMIT` |
| 冻结前 | 现金、可用 IC、账户状态、任务预算、当前计划版本 | `NO_CASH / NO_CREDIT / ACCOUNT_DISABLED / BUDGET_EXCEEDED / STALE_PLAN` |
| 撮合中 | STP、价格保护、FOK 全部可执行、批次同方向 | `SELF_TRADE / PRICE_LIMIT / FOK_UNFILLED / BATCH_SIDE_CONFLICT` |
| 推理前 | 端点健康、质量、请求数、Token 限额、并发、时间余量 | `NO_ROUTE / RATE_LIMITED / DEADLINE_TOO_CLOSE` |
| 提交后 | 每桶非负、冻结总计、现金守恒、额度守恒、序号唯一 | 停止写入，保留最后可靠日志和最小复现命令 |

<a id="s7"></a>

## 7. 任务订单、智能执行与推理网关

### 7.1 一个任务如何驱动交易

任务是用户给执行器的母单，普通交易所只接收标准价格和数量的子单。任务规划器负责拆分任务，交易 Agent 提交子单，路由器选择模型与端点，网关负责调用和计量。严格区分 `task_id → plan_version → child_order_id → trade_id` 与 `task_id → item_id → reservation_id → receipt_id` 两条链。两条链在资金与合约余额处汇合。IC 同质可替代，不声称某个 Token 物理来自某笔买单。

```mermaid
flowchart TD
  T["任务到达"] --> R["筛选合格模型与节点"]
  R --> P["估算用量、成本与完成时间"]
  P --> S{"有可消费库存？"}
  S -->|有| H["冻结额度或外部预算"]
  S -->|缺额| D{"还能等到竞价？"}
  D -->|能| B["提交批次子单"]
  D -->|不能| C["限价补购或外部兜底"]
  B --> F["接收成交与撤单"]
  C --> F
  F --> H
  H --> I["调用与按量结算"]
  I --> X{"还有剩余任务且未截止？"}
  X -->|有| R
  X -->|无| E["撤余、对账、生成账单"]
```

未买齐时只派发已有保障的任务项，其余等待或重新规划。外部兜底直接进入现金预留，不会生成虚构交易。无合格节点则按可恢复性进入等待或失败。

### 7.2 母单字段和状态

| 字段 | 默认规则 |
|---|---|
| `kind, workload_id, target_count` | P0 支持 CODE_EVAL、DOC、BATCH。workload_id 引用本地已注册任务集，条数 1–10000 |
| `allowed_instruments, allowed_external_models` | 顺序稳定的白名单。外部模型默认空，只有显式配置的候选可兜底 |
| `quality_min_bps, deadline_ms, budget_u` | 质量门槛、绝对截止时刻、正整数现金硬上限。不得放弃任一条件进行隐式降级 |
| `allow_external, allow_switch, max_parallel` | 默认 false、false、2。并发取任务、账户、端点三者最小可用值 |
| `policy, max_child_lots, slippage_bps, max_price_ticks?` | 默认 DEADLINE、5 手、200 bps。可选每手最高买价，单位 ticks。基准价格与保护价写进决策 |
| `input_estimate, output_cap, session_id` | 每个任务项的定长输入或保守上界、最大输出、缓存亲和键 |
| `auto_sell_surplus` | 默认关闭。开启时仅卖出任务净增剩余且当前未被占用的整手，经过库存策略，记录独立转售收入 |

**进度状态**　`CREATED → PLANNING → WAITING_FUNDS / WAITING_MARKET / RUNNING → DRAINING → COMPLETED / PARTIAL / FAILED / CANCELLED`。等待、执行与重规划之间可以循环。任务项独立保存 `READY、RESERVED、DISPATCHED、DONE、FAILED、UNKNOWN`。部分已运行时也可能同时有挂单，不能用一个任务状态替代两个列表。

- 创建后验证任务集、模型能力、预算和期限。每次重规划增加 `plan_version`，撤完旧的活动子单后再补量。迟到成交按真实结果记账，不得因计划版本变化丢弃。
- 人工取消、任务截止、运行结束、全部任务项确定结束或无项可重试时进入 DRAINING。立即停止派发、撤销挂单并释放未发送的保留。已经派发的请求继续结算。完成时间 `ts_ms < deadline_ms` 才计入按时完成数，晚到结果另列 `late_count`，费用照实记录。
- 全部按时完成记 COMPLETED。截止时完成部分记 PARTIAL，零个记 FAILED 并附原因。人工终止记 CANCELLED，保留已完成数量。未决回执未核清不能提前展示最终结清。任务完成表示请求执行成功，测试通过率等质量结果另列，不把模型答错等同传输失败。

### 7.3 从工作负载计算采购量

任务执行器保存未派发项、待决预留和已完成结果。以下变量统一按同一账户、合约及计划版本计算。已保留项不计入待采购，避免二次购买。

```text
need_ic       = sum(estimated_ic of READY items in this slice)
pending_ic    = sum(open_buy_leaves_lots for the same plan) * lot_ic
own_ic        = max(0, free_ic - earmarked_for_earlier_deadlines)
missing_ic    = max(0, need_ic - own_ic - pending_ic)
wanted_lots   = ceil_div(missing_ic, lot_ic)
budget_left_u = budget_u - spent_u - committed_u
affordable    = min(cash_free_u, budget_left_u) // (limit_ticks * tick_size_u)
child_lots    = min(wanted_lots, affordable, max_child_lots)
```

- `earmarked_for_earlier_deadlines` 仅是执行器同一轮规划时的临时分配，不写入交易资产桶。实际保留必须由内核确认。待确认意图也应计入 pending，拒单后冲回。
- 采购估算可以使用平均用量和安全系数，实际派发必须按最坏计费上界冻结。可按“当前批次保守上界 + 未来切片估值”滚动补仓。若预算仅够部分任务，按截止时间和 item_id 排序执行，可完成几项就先完成几项。
- 为每个端点分别估计 `remaining_ms = queue_ms + ceil(remaining_items / usable_parallel) × p95_item_ms + retry_buffer_ms`。若 usable_parallel 为零，先找下一可用时刻，找不到时排除该端点，禁止除零。还需检查跨分钟 RPM、TPM 容量。令 `last_buy_ms = deadline_ms - remaining_ms`。过了最后采购时间不得继续等待原报价。若整体已不可达，只对剩余能准时完成的任务项采取行动。
- 规划器产生 `Intent`，策略只读 `View(asof_seq)`。未成交挂单、部分成交、报价变化、故障恢复、接近截止及调用回执都是重规划触发。合并同一虚拟时刻重复唤醒。无状态变化时按限频定时器重试，避免不停下撤单。

### 7.4 执行算法与智能路由

| 算法 | 实现方式 | 建议级别 |
|---|---|---|
| DEADLINE | 可等到出清时参加预采购。剩余时间充裕则被动挂单，接近 last_buy_ms 时撤余并发受保护 IOC，必要时直接按量调用 | P0 默认 |
| TWAP | 将窗口分成 K 份，片 j 的累计目标为 `floor(Q × j/K)`。扣掉已成交和在途手数后发单，尾片统一对账 | P0 |
| OPPORTUNISTIC | 将当前可成交价格与同质外部参考价比较，低于阈值提前买入，否则等待，受截止策略接管 | P0 弹性用户 |
| VWAP | 用前几个完整交易日各时间桶的真实内盘成交量占比替代均匀权重。无历史或总量为零时回退 TWAP | P1 |
| QUALITY_AWARE | 在预算、质量和可用率约束内挑选预期总成本较低的路径，与任一时间执行算法组合 | P0 固定表，P1 实测特征 |

第一版 DEADLINE 使用可配置参数。CLOB 主动采购的保护价取用户设置的可选每手上限 `max_price_ticks`、买入时可比较的外部上限与 `floor(ask1 × (10000 + slippage_bps) / 10000)` 中可用项的最小值。不得超过账户或任务可付的最高手价。没有卖盘时不发主动单。不可直接拿外部未知价格作零。若从现在到 last_buy_ms 的余量超过 15 分钟，则优先考虑下一轮可赶上的集合竞价或挂最多参考价 90% 的 GTC。余量 1–15 分钟时检查卖盘深度，按可执行边际价格和预算发小额 IOC。余量不超过 1 分钟时重新估计剩余容量，比较可立即成交的内部订单与外部直接调用。无同质外部渠道时改用显式用户保护价或场景限价，仍不能超预算。

**先过滤再排序。** 过滤模型或版本白名单、上下文、工具能力、质量分、服务健康、速率、完工时间和现金上限。对每个候选计算下列成本，统一换成 u。

1. 已持有 IC 的机会成本可用当前可执行买盘估算，按实际使用部分分摊。仅用于路径比较，不重复记现金。
2. 缺额读取十档以上实际可用卖盘，逐档累计成本并求最差成交价。不可把卖一乘全部数量。若要补 4 手而仅有 2 手深度，只能将 2 手计为可立即成交，余量等待或另选路径。
3. 外部使用当前端点随输入、缓存、输出、请求费计算的直接费用。内部买入按整手付款，余量价值保守计零。计算任务现金预算时不要把外部调用和购买相同 IC 的成本同时加入。
4. 在预计现金成本与机会成本之和上加 `time_penalty_u + quality_penalty_u + switch_penalty_u`。惩罚系数在策略配置中给出，默认时间每秒 100 u、质量每低于满分 100 bps 加 10 u，切换仅额外加入未体现在预计用量中的时间和迁移开销。相同时优先当前端点、再按稳定 ID 排序。
5. 缓存键为 `(account_id,session_id,model_version,endpoint_id,prefix_digest)`。跨端点默认冷缓存。仿真设 TTL 为 300 秒，可被场景修改。新路径估计节省至少 5% 且可满足截止时间才切换，有故障时可绕过滞回条件。候选模型更换只在允许切换且任务可独立切片时执行，不能在流式输出中途拼接另一模型。

**换源例**　同一输入 10,000 Token，A 的缓存读取每百万 100,000 u，B 的普通输入每百万 600,000 u。两者输出价相同且无额外费用。A 命中时仅花 1,000 u，B 冷启动花 6,000 u，决策记录 `KEEP_WARM_CACHE`。缓存失效后若 A 普通输入每百万 1,000,000 u，则 A 花 10,000 u，满足其他约束时可切去 B。不得再次叠加已经计入冷输入的缓存罚金。

### 7.5 推理网关与三段式结算

```python
class Provider:
    def estimate(self, item, context):
        """返回能力、输入上限、输出上限、最坏成本、报价版本和剩余容量。"""
        raise NotImplementedError

    async def invoke(self, request, reservation_id):
        """返回归一化的调用回执。只可由已提交的派发队列调用。"""
        raise NotImplementedError
```

**预留。** 每个请求只允许一个结算渠道。内部调用按 `ceil((10 × input_upper + 40 × output_cap) / 10)` 保留 IC，输入全部按冷缓存计算。外部调用按固定报价版本、冷输入、最大输出及适用额外费用向上取整冻结现金。已知确定的 mock 工作负载允许使用精确上界，必须在夹具中标明。不能对真实请求默认缓存必命中。将端点等级、quote_id、输入和输出上限写入 Reservation。若无法给出可靠上界，禁止自动外部调用。

**派发。** 账户和端点分别维护按 UTC 整分钟分桶的 RPM、TPM 及在途计数。RPM 每发一项加一，TPM 预占 `input_upper + output_cap`。限定账户和端点均有容量后，才允许标记 DISPATCHED，写入持久化派发记录后调用适配器。未发送取消可释放预占，已发送的使用量按原时间窗口记，不转移到下一分钟。P0 采用保守 TPM 预占直到窗口结束，并发数回执后递减。速率上限降低时不追溯中止已发请求，暂停新增直至恢复。

**回执。** 只接受与 reservation_id、端点、尝试次数匹配的结果。校验 `cached <= total_input`，计算 `uncached=total_input-cached`。真实端点若已将推理开销计入 output，不能另加一次。校验实耗不超过保留，结转差额并关闭保留。使用量缺失、超额或相同 ID 回执内容冲突时隔离异常，保留冻结并发出对账事件。明确未执行的临时错误最多新建 1 次尝试，先关闭原保留。网络超时不代表未执行。

| 适配器 | 最少实现与防护 |
|---|---|
| `MockProvider` | 从本地夹具读取任务类别、用量、成功标记和延时。在虚拟时钟安排回执，不能用真实 sleep 驱动仿真。可注入离线、迟到、重复和丢失回执 |
| `LocalProvider` | P1 只在 PAPER 开启。由受信配置指定固定内网或本机兼容端点，用户只选择白名单模型。优先非流式、硬输出上限、连接及总超时，保留脱敏 usage 和结果摘要 |
| `QuoteOnlySource` | 仅提供新报价。若用真实截图或采集报价做模拟外采，明确标记 `simulated_external`。报价权限不包含调用权限 |

真实调用默认关闭。不同端点的 TTL、工具格式、缓存统计和可计费用量由独立适配器归一。只有支持稳定 usage、可验证输入上界和输出上限的端点才能自动核销。真实任务输入不落市场公开日志，不把浏览器传入的任意 URL 作为后端请求地址。P0 的代码评测只回放合成结果，P1 可让自托管模型返回文本，执行用户代码或模型代码属于独立沙盒项目。

### 7.6 完整账单样例 `task_mix`

准备一个独立 FAST 合约账户，起始 100,000 u 和 1,000 IC。创建 4 项任务，预算 29,000 u。每项全部冷输入 600、输出上限与实耗均为 100，因此每次恰好消费 1,000 IC。外部每个同等请求模拟价 10,000 u。外部兜底已开启，时限和容量足够。该验收使用脚本化子单策略，max_child_lots=2，08:56 完成第 1 项后只参加一次预采购。开批参考价 100，夹具用前一日收盘值 90 作为最近成交锚价（仅供选价，不插入当前逐笔）。仅一位卖方报 2 手 @90，另一侧买单 2 手 @95。两个候选价成交量与不平衡相同，按锚价选 90。09:00 出清后无新卖盘，最后一项走外部。

| 事件 | 账户可用 u | 任务已付 u | 任务承诺 u | 账户可用 IC |
|---|---:|---:|---:|---:|
| 创建并使用自有额度完成第 1 项 | 100000 | 0 | 0 | 0 |
| 提交 2 手 @95 BATCH 买单 | 81000 | 0 | 19000 | 0 |
| 仅 2 手 @90 成交，退差价 | 82000 | 18000 | 0 | 2000 |
| 第 2、3 项内部消费完毕 | 82000 | 18000 | 0 | 0 |
| 第 4 项外部按量预留 | 72000 | 18000 | 10000 | 0 |
| 外部回执完成 | 72000 | 28000 | 0 | 0 |

期末汇总为已完成 4 项，实际支付 28,000 u，预算余量 1,000 u，消耗 3,000 内部 IC，外部直接执行 1 项。将预算改成 27,999 u 且不再补充便宜卖盘，则第 4 项不得派发。允许先完成前三项，待截止后汇总 PARTIAL。这是工程边界验收，不要求做统计检验。

<a id="s8"></a>

## 8. 市场仿真与量化策略

### 8.1 两种场景和一个原则

`market100` 用于连续运行和课堂展示，`smoke_market` 用于验证整个交易链条。两者使用同一套订单、风控、撮合、清算和消费接口。**输入是任务、初始资产及外部条件，成交价格和数量只能来自撮合。** 禁止为 K 线补造成交，禁止把外部价格变动直接写入内部最新成交价。

`market100` 默认按北京时间模拟 2026 年 12 月，种子 42。下表都是合成参数，可在场景文件中调整。每类账户从 0 编号，偶数主用 FAST，奇数主用 PRO，初始额度只发给主用合约。每户虚拟资金 20,000,000 微元，不额外透支。表中“手”仅用于配置，初始化时乘 1,000 记为 IC。

| 账户前缀 | 数量 | 初始手数/户 | 每日任务数/户 | 优先行为 |
|---|---:|---:|---:|---|
| L 轻度开发者 | 48 | 160 | 3～5 | 自留后卖出多余库存 |
| H 重度开发者 | 32 | 200 | 7～9 | 优先保证交互任务，提前补缺 |
| B 弹性批处理 | 12 | 70 | 2～4 | 允许推迟 6 小时，低价分批买 |
| S 可替代任务 | 6 | 70 | 2～4 | 两个模型中选择符合质量与期限的一方 |
| M 做市商 | 2 | 20 | 0 | 用自有库存和现金提供流动性 |

每个合约初始分配到 49 名消费者和 1 名做市商。`market300` 将各类账户数乘 3，账户 ID 唯一，单户资产和行为规则保持不变。

合成负载生成器的每个背景任务默认包含一次模拟调用，普通输入 500、缓存输入 1,000、输出 100，恰好消费 1,000 IC。这里使用 `bound_mode=EXACT_FIXTURE`，mock 保证命中预置缓存，按确定的 1,000 IC 冻结。关闭夹具保证时，同样输入的最坏冷启动要先冻结 1,900 IC。可选长尾负载将三项同时乘 `k`，当 0～99 的随机数落入 0～89、90～98、99 时分别取 1、2、8。长尾模式会抬高平均需求，场景标签要显示这一差异。正常模式每日任务数在表内闭区间均匀抽取，开始时间在本地 09:05～21:00 均匀取整分钟，H 默认允许等待 10 分钟，L、S 允许 30 分钟。所有截止时间截断到本期结束前。按各类均值估算，L 每户每月富余 36 手，H 每户短缺 48 手，因此两个方向都有自然订单来源。

### 8.2 可重放的调度

1. 预生成任务到达事件并保存，策略视图只暴露已经到达的任务、持仓、本人订单和公开行情。混合交易模式每日 08:55 撤销连续阶段未成交委托并进入 FBA，08:56 发预采购唤醒，09:00 出清并切回 CLOB，其余按任务到达、盘口变化、定时器和风险事件唤醒。纯连续模式将预采购改为限价委托，纯集合模式等下一轮批次，超过截止时间由任务执行器决定兜底或失败。
2. 每个随机量独立取样。将 `[seed,actor_id,day_index,job_index,field]` 编为 UTF-8 紧凑 JSON 数组，取 SHA-256 前 8 字节按无符号大端整数解释，对区间长度取模后加下界。每日任务数用 `job_index=-1`。同一时刻的同类策略唤醒按账户 ID 排序，保留每个账户返回的意图顺序。
3. Python 只调用 `on_event(view, event) -> list[Intent]`。每次决策记录触发序号、策略版本、输入摘要、限价依据、意图 ID 和原因码。订单动作进入统一调度队列，禁止回调中递归撮合。合成反应延迟取 1～50 个虚拟毫秒，随机量中的 job_index 对应账户唤醒计数，成交、拒单和撤单都等核心确认后再更新策略本地状态。未确认指令也占用本地可下单额度。
4. 逐笔回放时读取原始输入，关闭自动策略和随机生成器。重新运行策略时仅重放外部条件、任务到达与初始配置，重新生成委托。两个模式分开命名，避免重复下单。

### 8.3 供需决策和风险限制

用已完成日的**请求需求量**更新预测，缺额被拒的需求也计入，避免把额度不足误判为需求下降。初值为表中任务均值乘 1,000。每日更新 `d = (3*d + yesterday_demand_ic + 2) // 4`。日内预测由今日剩余预估和之后整天预估相加，另加已到达、尚无额度保障的需求。下单前统一扣除同一需求的在途订单。

- **L** 每日预留预测用量，再留一天安全库存，最后一天安全库存归零。依据 `free_ic` 计算可卖整手，单次最多挂 4 手。距到期超过 3 天、1～3 天和不足 1 天的初始要价分别为外部同等服务参考价的 90%、70%、40%，向上取整到 tick。单次卖量由可卖余量和上限共同决定。每次更新先撤旧单，撤单确认后重算。遇到自用不足先尝试撤回卖单。
- **H** 以预测到期总缺口的 1/4 向上取整预采购，每轮最多 6 手，默认限价为参考价的 95%。当前任务没有足够库存时交给任务执行器补购，预采购策略不对同一缺口重复发单。
- **B** 仅在最优卖价不高于参考价的 75% 时提前成交。到截止前 15 分钟仍有缺口则放宽到可用替代渠道的实际成本，并受任务剩余预算限制。
- **S** 同一任务只准有一个活动采购计划。比较预计完成成本时包含缓存失效、切换时间和排队风险。切换前取消旧计划未成交部分，已成交资产保留原合约，不能按比例兑换成另一种模型额度。

临期估算应区分消费能力和名义持仓。若未来每分钟最多还能消费 `r_ic`，剩余时长为 `rem_ms`，则自由库存中可自用部分上界为 `min(free_ic, r_ic * rem_ms // 60000)`。有离散窗口时改为累计各窗口可用量。原始 TPM 要先按工作负载折算，不能直接拿 Token 数与 IC 比较。若受限的是整个服务端，买家也可能无法消费，禁止假定卖单必然成交。

### 8.4 临期库存做市

M 只在连续阶段双边报价，集合阶段每轮只选一个方向，库存低于目标时买入，高于目标时卖出，相等时休息。只为主用合约报价，每侧最多一笔有效委托。设 `q` 为做市商总持有整手数，包含卖单冻结，`D` 为一天的毫秒数。下列是可直接实现的初版启发式规则。

```python
D = 86_400_000

def quote(q, rem_ms, ref, mid, free_lots, cash_free_u, tick_size_u=100):
    target = 20 * min(rem_ms, 3 * D) // (3 * D)
    center = ref * 9 // 10 if mid is None else (3 * mid + ref) // 4
    skew = max(-10, min(20, q - target))
    fair = max(1, center - skew * max(1, ref // 200))
    half = max(1, ref // 50)
    bid = min(fair - half, ref - 2)
    ask = max(1, min(fair + half, ref - 1))
    buy = 0
    if bid > 0 and bid < ask and rem_ms > 3_600_000:
        buy = max(0, min(2, 40 - q, cash_free_u // (bid * tick_size_u)))
    sell = min(2 if rem_ms > 3_600_000 else 6, free_lots)
    return bid, buy, ask, sell
```

仅在撤单确认后调用，`ref` 必须是有效且可替代的每手参考价，至少 3 ticks。缺少可信参考时撤单暂停。盘口双边齐全时取剔除本人订单后的中间价向下取整。只发正数量的订单。正常阶段使用被动报价，买价不高于卖一减一跳，卖价不低于买一加一跳。无法维持正价和正点差时跳过该侧。临期最后一小时停买，最后十分钟允许按买一价发限价 IOC 减仓，有价无量时接受剩余作废。做市账户之间使用不同唤醒偏移，每 15 个虚拟分钟检查一次，价格冲击立即触发重估。

### 8.5 事件控制台与运行指标

所有冲击写成有唯一 ID 的外部输入，记录生效时间、目标、持续时间和参数。临时影响到期移除对应 ID，按剩余有效配置重算，避免恢复旧值时覆盖后续冲击。

| 事件 | 推荐默认行为 | 可观察结果 |
|---|---|---|
| `PRICE_CUT` | FAST 外部参考价下降 50%，持续到期末 | 策略撤改、参考折价变化 |
| `OUTAGE` | 一个供应端点离线 30 分钟 | 任务重新选择渠道或排队 |
| `DEADLINE_RUSH` | 为每个 H 在 1 小时内追加 4 次紧急任务 | 买盘、执行缺口、额外成本 |
| `RATE_LIMIT` | 一个端点的速率上限降低 75%，持续 1 小时 | 有效库存和预计等待变化 |
| `WHALE_SWEEP` | 一个指定有资金的 H 发最多 12 手、有保护价的 IOC | 多档成交、滑点或部分撤销 |
| `MODEL_LAUNCH` | 引入一个可供替代的新外部模型报价 | 可替代任务调整计划，不改旧合约 |

建议展示有效订单数、成交手数、成交额、买卖价差、库存曲线、核销与作废 IC、超预算拦截数和任务完成率。做市盈亏单独统计，用现金总额加按可执行买盘逐档估算的库存变现额，减去期初同口径权益和净入金。无买盘覆盖的余量保守计零并单列数量。消费账户另列实际采购、转售收入与外部支出。禁止将内部转账计为全体净收益。

全月压缩到 5 分钟相当于 8,928 倍速。跳到下一事件时间，禁止逐毫秒轮询。盘口通知按订阅合约和活跃任务分派，做市重报价合并同一时间的重复唤醒，行情显示可以降频，交易事件不能丢。记录事件处理速率、积压长度与实际倍速，性能不足时降低播放速度。

### 8.6 可独立执行的成交夹具

`smoke_market` 只启用 FAST，禁用随机策略，取 12 月 1 日。卖方 A、B 分别持有 3、4 手，买方 C、D 分别持有 100,000 微元。其他初始余额为零。

1. 08:56 依次提交 A 卖 3 手 @88、B 卖 2 手 @90、C 买 3 手 @92、D 买 2 手 @90，均为 BATCH。
2. 09:00 唯一最大成交量出清价为 90，成交 5 手，C、D 分别花费 27,000、18,000 微元。
3. 09:01 B 挂出剩余 2 手 @92，随后 C 发 2 手 @93 的 IOC。成交价 92，成交额 18,400 微元。
4. C 按标准任务消费 1,000 IC。此时 A、B、C、D 的现金依次为 27,000、36,400、54,600、82,000 微元。C、D 分别剩余 4,000、2,000 IC，全部冻结为零。
5. 直接推进到 T，核销累计 1,000 IC，作废累计 6,000 IC，总现金仍为 200,000 微元。重新播放相同输入，成交顺序、余额、到期记录应逐项相同。

<a id="s9"></a>

## 9. 外部报价、价格指数与成交行情

### 9.1 两条数据流与一个可重放时钟

| 数据流 | 权威输入 | 输出 | 禁止的操作 |
|---|---|---|---|
| P0 内部市场 | 核心已提交的订单簿变更和成交事件 | 深度、逐笔、K 线、成交量、VWAP | 用中间价、外部牌价或虚构成交填空 |
| P1 外部市场 | OpenRouter 端点快照或离线样本 | 替代成本、路由候选、TPI | 写入订单簿、铸造 IC、把调用量当成交易量 |

P0 通关无需网络。外部参考价在合成场景中由 `FAST-202612=100`、`PRO-202612=400` ticks 起步，随模拟事件更新。P1 只有显式指定合约和真实模型的映射，才允许外部价格影响策略。不得假定两个模型名称相似就可以互相交割。

Python 侧定义 `QuoteSource.poll() -> list[RawSnapshot]`、`normalize(raw) -> list[Quote]`、`compute_index(asof_ms, basket, quotes)` 三个独立入口。外部任务仅投递输入，统一排序后才能被策略看到。保存源站观测时间 `observed_at_ms`、本系统首次可用时间 `ts_ms` 和 `seq`。策略做时间回溯关联时，以不晚于决策事件的 `(ts_ms,seq)` 为界，禁止按事后修正的时间回填。回放读取已保存输入，禁止重连外部服务。

### 9.2 P0 盘口、成交与 K 线投影

- 每个合约独立维护买卖价位聚合量。快照含截至该时点的序号、买价降序、卖价升序，默认各十档。增量传递变更后该价格的**绝对剩余手数**，零表示删除。全局序号可因其他品种事件跳号，订阅流单独带上一次的 `prev_seq`。无法续接就重新取快照。全量价位在服务端维护，十档边界变化时同时推送移出和新补入的价位。
- 只消费一份去重后的成交事实，同一笔的买卖回报不能各算一次。连续竞价记录主动方向，集合竞价标为 `AUCTION`。竞价期可展示预计出清价、可撮合量和不平衡量，最终出清后才计成交。
- 周期支持 1 分钟、5 分钟、1 小时和自然日。日线按上海时间零点分桶，其余按 `start_ms = ts_ms // interval_ms * interval_ms`。区间左闭右开。按事件顺序取首末成交价和最高最低价，累加 `volume_lots = Σ qty_lots`、`turnover_u = Σ(px_ticks × qty_lots × 100)`。VWAP 用 `turnover_u / (100 × volume_lots)`，仅显示时舍入。无成交桶返回空，成交量为零，不能据此生成策略价格。
- 测试同桶成交 `(价,量) = (98,2), (105,1), (99,3)`，预期 OHLC 为 `98/105/98/99`，6 手，59,800 u，VWAP 约 99.6667 ticks。下一桶边界的成交单独计。重复消费同一成交事件后结果不变。

建议保留全量逐笔，K 线作为可重建的查询缓存。每个投影分区记录上次成功处理的位置。一次事务内更新分桶和读取位置。遇到新价格事件后，用同一序号下的合约状态对照盘口最优档，发现价位数量为负或连续撮合结束后买一不低于卖一时停止该投影并报警。盘口未同步期间，策略使用核心快照，不能把断流当成无挂单。重建测试需比较完整重放和中途快照恢复后的最后十档价位、逐笔数、逐桶成交额。

### 9.3 P1 OpenRouter 只读适配器

参考 [端点查询](https://openrouter.ai/docs/api/api-reference/endpoints/list-all-endpoints-for-a-model)、[定价字段](https://openrouter.ai/docs/guides/overview/models) 和 [缓存与节点亲和性](https://openrouter.ai/blog/tutorials/prompt-caching-sticky-routing/)。模型白名单写入配置。按文档用服务端环境变量 `OPENROUTER_API_KEY` 设置 Bearer 凭据，只访问 `GET https://openrouter.ai/api/v1/models/{author}/{slug}/endpoints`。默认关闭，缺密钥则明确显示离线。启用报价采集不授予推理调用权限。

建议每 300 秒采样，最大并发 3，单请求超时 8 秒。超时、429、5xx 最多重试两次，尊重 Retry-After，否则按 1、2 秒退避。401/403 停止采集并报警。保留脱敏响应、批次号与响应摘要，不记录请求头。超过 900 秒的报价标记过期，排除于新决策和指数计算。断网保留历史序列，不自动混入合成数据。

| 规范字段 | 来源及处理 |
|---|---|
| `model_id, provider_name, endpoint_tag, quantization` | 遍历 `data.endpoints[]`，端点用 `tag`，缺失时用稳定名称组合并检测冲突。相同批次同一端点只留一份 |
| `in_pm, out_pm, read_pm, write_pm` | `pricing.prompt/completion/input_cache_read/input_cache_write`。美元每 token 的字符串用 Decimal 乘以 10¹² 转为每百万 token 的微美元。保留精确值 |
| `request_usd_micro` | `pricing.request × 10⁶`，每请求只加一次。对应端点明确无请求费时记零 |
| `context_length, max_completion_tokens, latency_last_30m, throughput_last_30m, uptime_last_30m` | 记录原单位和分位数，缺测保留 null，不能用零延迟代表未知 |

价格为零表示免费。关键单价缺失、负数、非有限、含未支持的条件费率 `overrides` 或额外必收费项时，归档并记录排除原因。未知缓存读价时可按普通输入保守估算并标注，需单独付费写缓存却缺写价时不得给出确定报价。同名模型跨节点切换默认冷启动。离线夹具至少包含两个正常节点，以及重复、陈旧、缺字段、限流、变价各一条，经过与在线数据相同的转换器。

每个完整快照只替换对应模型的端点集合，前一批出现、本批成功响应却消失的端点立即标记下线。采集失败与成功返回空集合要分开处理，前者仅增加报价年龄。多模型采样按批次封口后统一算指数，批次内结果按模型和端点标识排序，记录本次缺失及沿用的成分。时钟加速时只读取已经录制的相对时间序列，不随虚拟时间倍速增加外网调用。输入报价至少保留来源类别、时钟映射及计价配置版本，现场可以离线复现任意一次替代成本变化。

### 9.4 TPI 计算与合约参考价

TPI 是本项目定义的**固定工作负载挂牌成本指数**。下表为每次请求的标准 token 数。REASON 按长输出估算，AGENT 假设已预热。两者都不承诺模型能力等价。

| TPI 后缀 | 普通输入 U | 缓存读取 H | 输出 O |
|---|---:|---:|---:|
| ALL | 3000 | 0 | 1000 |
| CODE | 5000 | 0 | 3000 |
| REASON | 1000 | 0 | 4000 |
| INPUT | 9000 | 0 | 1000 |
| OUTPUT | 1000 | 0 | 9000 |
| AGENT | 1000 | 8000 | 1000 |

1. 对每种负载先校验端点的上下文和输出上限。每次请求微美元成本 `C = request_usd_micro + (U × in_pm + H × read_pm + O × out_pm) / 10⁶`。实际路由若还要写缓存，写入量从普通输入中拆出后按写价独立计算。中间结果保留 Decimal。
2. 固定篮子版本、模型和供应商白名单、起始快照与基期。每家供应商取其合格端点成本中位数，每个模型再取供应商中位数，模型间等权平均得到篮子成本 B。保存 `TPI = 100 × B(t)/B(base)`，四舍五入显示四位小数。某模型无有效供应商或基期成本为零时输出缺值。记录覆盖率与实际成分，换篮子另开版本。
3. 映射合约参考价只用绑定模型的 ALL 成本 C_m。固定仿真兑换系数 F，单位为虚拟元/美元。按 §3 计算标准负载所需 IC。每手参考 `ref_ticks = ceil(C_m × F × 1000 / (IC × 100))`。这是策略参考，实际任务要根据自身输入、可用容量和缓存重新算价。免费时参考可为零，禁发零价交易单。
4. 合成样例中，一个节点输入和输出分别为每百万 token 1、4 美元，固定费为零。ALL 花费 7000 微美元，核销 7000 IC，F 取 7 则每手 70 ticks。若篮子含两个模型，基期成本为 7000 和 14000，当前为 7000 和 18200 微美元，TPI-ALL 应为 120.0000。这两组数据作为固定回归测试。

<a id="s10"></a>

## 10. 接口、事件协议与权限

### 10.1 对外协议约定

所有路径基于 `/api/v1`。以下表格中 `R` 代表 `/runs/{run_id}`。HTTP 使用 UTF-8 JSON，未知字段报错，ID、单位与 §3 一致。时间范围一律左闭右开。分页使用 `after_seq` 或不可伪造的游标，默认 100，最多 1000。稳定排序使用 `(seq,entity_id)`，不使用前端页码推测事件连续性。

默认绑定 `127.0.0.1`。本机课堂版用启动时生成的随机管理凭据兑换短时会话，登录信息由私密启动终端展示，不进入普通日志。HTTP 与 WS 使用同源 HttpOnly、SameSite=Strict cookie，写操作含 CSRF 令牌并校验 Origin。单机还可用命令行 Bearer 凭据。WebSocket 禁止把长期密钥放进 URL。用户角色如下。

| 角色 | 允许操作 |
|---|---|
| observer | 公开盘口、逐笔、指数、匿名汇总。不得看到他人账户、任务输入、订单标识映射或策略细节 |
| trader | 公开数据和本人交易、任务、委托、资金、持仓、策略。account_id 由会话绑定 |
| operator | 创建和控制运行、注入情景、审计、显式选择一个模拟参与者进行代操作。记录 operator_id 与被操作账户 |
| internal | 日历、发行、回执、策略运行器。只在进程内部使用，不注册为公网管理路由 |

除会话创建和退出之外，所有写请求必需 `Idempotency-Key`。会话创建须校验同源与本机凭据，创建成功后再使用 CSRF 令牌。键作用域为 `(run_id,actor_id,key)`，创建运行时用独立全局作用域。指纹包含 HTTP 动词、规范化路径、目标账户、Schema 版本及解析默认值后的请求体。相同键同指纹返回原始响应，包括业务拒绝，同键异指纹返回 409。检查覆盖在途和已提交两类请求。重启后从日志还原，先查去重后做状态检查。内部命令采用确定的 command_id。

正常写请求在持久化后返回 200 或 201。排队等待超过 2 秒时可返回 `202 + command_id` 和查询路径，表示未拿到最终结果。进队前已满则 429，不得声称受理。等待期间不允许自动生成新键重发。暂停状态下人工请求可查询 `QUEUED`。进程崩溃造成未提交队列丢失时，原键查无结果后可重试，不能将仅存在内存的 202 当成成交。

### 10.2 HTTP 路由清单

| 方法和相对路径 | 关键字段 | 返回或效果 |
|---|---|---|
| `GET /health`、`GET /ready` | 无 | 进程存活、writer 可用、日志与投影水位，不返回密钥 |
| `POST /session`、`DELETE /session` | 本机访问凭据，角色由服务端查表 | 建立或清理会话，返回 CSRF 与可用账户 |
| `POST /runs`、`GET /runs` | `scenario, seed, mode, market_mode, config_version` | 唯一运行号、规则摘要、可用回放区间 |
| `GET R/state` | 无 | 时间、速度、模式、阶段、暂停标志、last_seq、积压量 |
| `POST R/control` | `action, speed?, target_ms?` | START、PAUSE、RESUME、STEP、SET_SPEED、SEEK_FORWARD、STOP |
| `POST R/shocks` | `shock_id, kind, target_id, effective_ms, duration_ms?, params` | 计划、实际开始和结束序号。只对 SIM |
| `POST /replays` | `source_run_id, target_seq?` | 创建独立 replay_id 和只读视图，可用 `POST /replays/{id}/seek` 定位 |
| `GET R/snapshot` | `instrument_id, depth, account_id?, cut_seq?` | 指定订阅范围的完整一致快照与 last_seq |
| `GET R/instruments`、`GET R/book` | 合约 ID、档数、是否含指示价 | 合约定义、交易阶段、买卖聚合档、竞价汇总 |
| `GET R/trades`、`GET R/bars` | `instrument_id, from_ms, to_ms, interval?` | 去重逐笔或 OHLC、手数、成交额、VWAP |
| `GET R/quotes`、`GET R/indices` | `model_id?, basket?, asof_ms?` | 供应商报价、成分、时效、基期与来源 |
| `POST R/orders` | §10.3 下单体 | 订单 ID、累计成交、状态、冻结余量、命令水位 |
| `POST R/orders/{id}/cancel` | 可选 `reason` | 最终订单快照与撤销量 |
| `POST R/orders/{id}/replace` | 新单字段与新 client_order_id | 原单终态与新单，或整批拒绝 |
| `GET R/orders`、`GET R/orders/{id}` | 状态、client_order_id、task_id | 本人订单、成交和撤单详情 |
| `GET R/commands/{command_id}` | 也支持 `GET R/commands?key=…`，键限当前会话 | QUEUED、COMMITTED 或 REJECTED 及原结果 |
| `GET R/accounts/{id}/balances`、`GET R/accounts/{id}/ledger` | `instrument_id?, ref_id?` | 现金、持仓分桶、可审计分录 |
| `POST R/tasks`、`GET R/tasks` | §10.3 任务体或状态过滤 | 创建或分页查询任务 |
| `GET R/tasks/{id}`、`POST R/tasks/{id}/cancel` | 任务号 | 进度、预算、回执、停止结果 |
| `GET R/tasks/{id}/timeline` | 分页游标 | 决策、子单、成交、分录、保留与回执的关联 |
| `GET R/strategies`、`POST R/strategies/{id}/control` | 启停、可调参数白名单 | 参数版本、状态、在途订单。停策略默认撤该策略余单 |
| `GET R/decisions`、`GET R/metrics` | 策略、账户或时间范围 | 可读原因、行情依据和运行指标，仅授权范围 |
| `GET R/audit/check` | 只读 | 返回最近提交点的守恒检查、摘要及未决项，操作员可见 |

控制指令与市场命令分队列，暂停时必须仍能处理恢复和定位。首版同进程只运行一个可写 run，可附加多个读视图。新建可写 run 时旧运行未结束返回 `RUN_BUSY`，不自动覆盖。重置使用新 run_id，旧日志保持不变。回放视图允许查询和本地播放控制，不暴露交易和场景写接口。

### 10.3 直接用于契约测试的 JSON

**下单。** 在已开放的连续阶段向 `POST /api/v1/runs/demo-01/orders` 提交。演示假设调用者账户已绑定。策略内部提交时才允许带服务端生成的 task_id、decision_id、plan_version。

```json
{
  "client_order_id": "web-0001",
  "instrument_id": "FAST-202612",
  "side": "BUY",
  "type": "LIMIT",
  "tif": "GTC",
  "post_only": false,
  "price_ticks": 100,
  "qty_lots": 6
}
```

以下是 §6.2 两档成交后的示意响应。ID 与序号用于说明字段，验收按实际运行顺序生成。

```json
{
  "run_id": "demo-01",
  "command_id": "cmd-82",
  "last_seq": 147,
  "result": {
    "order_id": "o-00000003",
    "client_order_id": "web-0001",
    "status": "PARTIALLY_FILLED",
    "filled_lots": 5,
    "cancelled_lots": 0,
    "leaves_lots": 1,
    "cash_held_u": 10000,
    "trade_ids": ["t-00000001", "t-00000002"]
  }
}
```

**任务。** 在 2026-12-01 09:00 北京时间之前提交，截止时间为当日上午 10:00。`classroom-code-100` 是合成的 100 项本地任务集，按 §7 逐项计费。模板内的测试记录和模型评分均由夹具提供。

```json
{
  "client_task_id": "class-code-01",
  "kind": "CODE_EVAL",
  "workload_id": "classroom-code-100",
  "target_count": 100,
  "budget_u": 6000000,
  "deadline_ms": 1796090400000,
  "allowed_instruments": ["FAST-202612", "PRO-202612"],
  "allowed_external_models": ["mock-fast", "mock-pro"],
  "quality_min_bps": 7800,
  "allow_external": true,
  "allow_switch": true,
  "max_parallel": 2,
  "policy": "DEADLINE",
  "max_child_lots": 5,
  "slippage_bps": 200,
  "auto_sell_surplus": false
}
```

**出错。** 400/422 用于请求结构或业务规则错误，401/403 用于身份与权限，404 用于不可见实体，409 用于与现有状态冲突，429 用于限流，503 用于恢复或不可写。所有错误含稳定的 `code` 和 `retryable`。校验阶段尚未生成 command_id 时返回 null。

```json
{
  "command_id": "cmd-83",
  "code": "NO_CASH",
  "retryable": false,
  "message": "当前可用资金不足，无法冻结整笔买单。",
  "details": {"required_u": 60000, "available_u": 21100},
  "last_seq": 148
}
```

### 10.4 事件信封与 WebSocket

订阅入口 `/api/v1/ws/runs/{run_id}`。客户端提交 `subscribe` 消息，请求合约、档数和频道。服务端按会话裁剪，先原子捕获已提交投影 cut_seq 并注册订阅，再返回 `subscribed`，同时保留该快照 10 秒。客户端取 `GET R/snapshot?cut_seq=...`，加载期间暂存后续批次。快照已释放返回 `409 SNAPSHOT_GONE`，重新握手。避免快照正好落在推送批次中间。

```json
{
  "op": "subscribe",
  "instruments": ["FAST-202612"],
  "channels": ["book", "trades", "orders", "balances", "tasks", "clock"],
  "depth": 10
}
```

以下为仅订阅公开逐笔频道时的增量样例。prev_seq 是上一批已覆盖的全局水位。本批只显示授权可见的事件，隐藏事件导致的间隔合法。last_seq 必须位于完整命令边界。

```json
{
  "op": "batch",
  "run_id": "demo-01",
  "prev_seq": 132,
  "last_seq": 147,
  "events": [
    {"v":1,"seq":135,"cmd_seq":82,"ts_ms":1796086801000,"kind":"TradeExecuted","payload":{"trade_id":"t-00000001","instrument_id":"FAST-202612","px_ticks":96,"qty_lots":2,"turnover_u":19200,"aggressor":"BUY"}},
    {"v":1,"seq":138,"cmd_seq":82,"ts_ms":1796086801000,"kind":"TradeExecuted","payload":{"trade_id":"t-00000002","instrument_id":"FAST-202612","px_ticks":99,"qty_lots":3,"turnover_u":29700,"aggressor":"BUY"}}
  ]
}
```

| 事件 payload | 必备字段及消费方式 |
|---|---|
| `BookDelta` | instrument_id, side, price_ticks, remaining_lots。按绝对量替换，0 删除 |
| `OrderUpdated` | order_id, status, filled_lots, cancelled_lots, leaves_lots, reason。以新快照覆盖旧快照 |
| `AuctionCleared` | auction_id, instrument_id, px_ticks 或 null, qty_lots, imbalance_lots。单独汇总，不再生成一条 Trade |
| `BalanceChanged` | account_id、cash 三桶、各受影响合约 IC 三桶及累计 used、expired。只推本人 |
| `LedgerPosted` | posting_id, asset, amount, bucket, ref_id, before, after。只交审计和授权账户 |
| `TaskUpdated` | task_id, plan_version, state, completed_count, late_count, spent_u, committed_u, reason_code |
| `CallSettled` | reservation_id, task_id, item_id, source, usage, used_ic, charged_u, released_ic, expired_ic |
| `DecisionRecorded` | decision_id, observed_seq, strategy_id, reason_code, features, intent_ids。支持查询依据 |
| `PhaseChanged / InstrumentExpired` | instrument_id, phase, effective_ms, next_transition_ms。用于限制表单 |
| `QuoteUpdated / ShockStarted / ShockEnded` | source, target_id, version, effective_ms, quote_id 或 shock_id |

内部事件额外带 command_id、actor_id、关联 task_id 和因果来源，经过公开频道裁剪后才能发送。每 50–100 ms 墙钟时间聚合已提交批次，所有交易事实按 seq 顺序保留。15 秒心跳，45 秒无响应关闭。单客户端缓冲超过 256 批或 4 MiB 后发送 `resync_required` 并断开，前端重取完整快照。不得阻塞撮合线程。快照、WS 和 REST 都必须按同一 run 与角色构造。

<a id="s11"></a>

## 11. 存储、回放、运行环境与故障恢复

### 11.1 唯一提交点

运行目录包含 `manifest.json、journal.sqlite、snapshots/、inputs/、exports/`。manifest 固化 run_id、模式、种子、解析后的配置及摘要、场景版本、引擎构建号、策略版本、时区、计量版本、输入文件摘要和创建时间。摘要基于规范 UTF-8 JSON，键按字典序、无浮点特殊值、无额外空白。代码变更后不悄悄用新规则覆盖旧运行。

SQLite 由 writer 单独写，启用 WAL、外键和可靠同步。以下为日志核心表的起始迁移，业务投影可落在独立库。`JSON` 在 SQLite 使用 TEXT，二进制快照独立存放。同一个数据库可容纳单个或多个运行，所有唯一键保留 run_id。

```sql
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
CREATE TABLE runs (
  run_id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,
  last_cmd_seq INTEGER NOT NULL DEFAULT 0,
  last_seq INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL
);
CREATE TABLE commands (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  cmd_seq INTEGER NOT NULL, command_id TEXT NOT NULL,
  ts_ms INTEGER NOT NULL, actor_id TEXT NOT NULL, idem_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL, body_json TEXT NOT NULL,
  reply_json TEXT NOT NULL, first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL,
  PRIMARY KEY(run_id,cmd_seq), UNIQUE(run_id,command_id),
  UNIQUE(run_id,actor_id,idem_key), CHECK(first_seq <= last_seq)
);
CREATE TABLE events (
  run_id TEXT NOT NULL, seq INTEGER NOT NULL, cmd_seq INTEGER NOT NULL,
  ts_ms INTEGER NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
  PRIMARY KEY(run_id,seq),
  FOREIGN KEY(run_id,cmd_seq) REFERENCES commands(run_id,cmd_seq)
);
CREATE INDEX event_time ON events(run_id,ts_ms,seq);
CREATE INDEX event_kind ON events(run_id,kind,seq);
CREATE TABLE snapshots (
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  cmd_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL, path TEXT NOT NULL,
  digest TEXT NOT NULL, version INTEGER NOT NULL,
  PRIMARY KEY(run_id,cmd_seq)
);
CREATE TABLE outbox (
  run_id TEXT NOT NULL, reservation_id TEXT NOT NULL, cmd_seq INTEGER NOT NULL,
  state TEXT NOT NULL, request_ref TEXT NOT NULL,
  PRIMARY KEY(run_id,reservation_id),
  FOREIGN KEY(run_id,cmd_seq) REFERENCES commands(run_id,cmd_seq)
);
```

一个逻辑命令只生成一个结果和一个连续事件区间。先在单写线程做幂等检查和内核变更，再在同一事务中写 commands、events、对应 outbox 与运行水位。提交成功才推进公开快照并发送回执。以 `cmd_seq` 为边界做快照，不能在多笔成交中间截断。批量提交可一次落盘多个连续命令，要求整批成功后才能对外发布，失败时回滚整批并恢复内核。初版每命令一事务，压测后再启用分组。

### 11.2 派生视图

| 表或集合 | 主键与索引 | 更新规则 |
|---|---|---|
| `orders` | run_id、order_id 唯一。按账户、合约、状态、task_id 查询 | 只用更大 seq 覆盖，client_order_id 对同一账户唯一 |
| `trades` | run_id、trade_id，索引 instrument_id、ts_ms、seq | 仅追加，买卖订单和批次均关联 |
| `postings` | run_id、posting_id、line_no，按账户与 ref_id 索引 | 同组分录平衡，和水位一起提交 |
| `balances / positions` | run_id、account_id、asset | 最后已提交绝对余额 |
| `tasks / items / calls` | run_id 加各自主键，按 task_id 查询 | 保存预算与调用状态，回执唯一 |
| `decisions / shocks` | run_id、decision_id 或 shock_id | 保存特征摘要、关联意图及开始结束序号 |
| `bars / book_levels` | 合约、时间桶或价格档，均含 run_id | 从成交与盘口事件构建，重启可重建 |
| `quotes / indices` | 来源、报价或篮子版本、observed_at_ms、seq | 可回溯数据何时被策略看到 |
| `projection_offsets` | run_id、投影名 | 保证查询和 WS 快照引用相同水位 |

P0 可先在内存维护最新 book、orders、balances、tasks，历史通过 SQLite 查询。P1 用独立消费者把同一已提交事件流投影到 PostgreSQL，按 `(run_id,seq)` 去重。Parquet 按运行、事件类型和日期导出，只作分析与归档。投影落后要显示水位，不能让策略据过期投影下单。日志不得包含认证头、密钥或完整私有提示词，真实任务记录内容摘要和已授权的脱敏结果引用。

### 11.3 三类恢复目标

1. **界面回看**　只折叠已提交事件至目标命令边界，不执行撮合、发单、采集或推理。若请求的 seq 在命令中间，定位到上一完整命令并返回 actual_seq。
2. **校验重放**　从初始配置重建 C++ 内核，按 cmd_seq 喂入全部已记录命令，包括策略生成的子单和已录制回执。策略、定时器和网络生成器全部关闭。逐组比对事件类型、业务字段、订单优先次序、资产和状态摘要。首次差异输出 cmd_seq、expected、actual 和前 20 条输入。
3. **继续运行**　除恢复内核外还要重建虚拟时钟、待处理计划、活动冲击、任务进度、未决调用、去重表、策略状态和已消费输入位置。恢复已提交的未来定时意图，不能从整份负载表的开头再跑。P0 可先支持从创世输入重建全部运行状态，P1 优化为最近快照加尾部日志。

执行器对所有定时事件分配稳定 timer_id。每个写入未来队列的操作与消费当前 timer_id 的动作，都随对应命令持久化为 `TimerScheduled / TimerConsumed`，或保存在同一事务内的版本化 runtime_delta。外部适配器只允许在提交后触发。恢复时按 timer_id 去重。策略的 `on_event` 唤醒也用这套机制，避免崩溃后少发或重复发单。重启后不会必然收到外部尚未确认的人工请求，客户端按原键查询重送。

**快照内容**　完整价位与每档 FIFO、活动与终态索引所需数据、账户及累计桶、计数器、阶段、批次锚价、任务与保留、速率窗口、端点状态、策略版本和内部状态、定时堆、模拟输入游标、日志水位。先写临时文件并同步，原子改名后再登记 snapshots。损坏或版本不匹配时退到更早快照或从头重建。摘要只包含排序固定的领域字段，不含内存地址、墙钟耗时或 WS 会话。区分 `core_digest` 和包含定时器等信息的 `runtime_digest`。

**外部调用恢复**　写入预留后生成 `PENDING` 派发记录。派发前在 writer 中原子确认 `MarkDispatched` 并改为 `SENDING`，随后 worker 才能调用。回执经 sequencer 结算，事务内变更为 `SETTLED`。崩溃留下的 SENDING 项无法仅凭本地日志断言供应商未执行。优先按供应商请求号查询，若支持已验证的幂等请求可用原号重试，否则转人工对账状态。严禁声称跨网络绝对只执行一次。离线 mock 用稳定 reservation_id 和已录入的任务参数生成唯一回执。

### 11.4 构建和启动约定

建议开发环境为 Linux 或 WSL2、C++20 编译器、CMake、Python 3.12、uv、Node.js 22 与 npm。具体补丁版本由开发时验证并提交锁文件。建议 `scikit-build-core` 构建原生扩展 `tokenx._core`，开发环境与发行 wheel 使用同一 CMake 目标。开发时 Vite 将 API 和 WS 代理到本机服务，发布时 FastAPI 托管打包后的静态文件。统一执行入口由实现者写入 Makefile。

```bash
make bootstrap
make test-core
make test
make demo
make e2e
make bench
make package-demo
```

| 命令 | 需要实现的行为 |
|---|---|
| `bootstrap` | 检查本地工具链、安装锁定依赖、构建 C++ 扩展、生成前端类型。首次安装可联网，不能要求模型账号 |
| `test-core` | CMake Debug 构建并运行 CTest，支持 `SANITIZE=1` |
| `test` | C++、Python、协议、SQL 迁移、前端单测、golden 与回放校验。关键失败返回非零 |
| `demo` | 无需公网，启动已构建前端和 API，默认本机 8000 端口，加载 classroom 并暂停在 08:54 |
| `e2e` | 用临时数据目录和独立端口启动完整产品，跑浏览器测试，关闭自己的子进程 |
| `bench` | Release 内核和端到端两套压测，记录配置与结果，不自动拉取外部数据 |
| `package-demo` | 打包匹配平台的 wheel、前端产物、离线夹具、锁文件、启动说明、脱敏样例运行与检查脚本，排除 .env 和私人数据 |

```bash
uv run tokenx run --scenario smoke_market --seed 42 --until-expiry
uv run tokenx run --scenario market100 --seed 42 --speed max
uv run tokenx replay --run-id demo-01 --verify
uv run tokenx check --run-id demo-01
uv run tokenx export --run-id demo-01 --format jsonl
```

上述 `demo-01` 是占位运行号，实际使用启动命令打印的 ID。程序启动时打印配置摘要、运行号、监听地址、脱网状态及日志路径。默认不删除已有运行。演示包在同平台全新目录做一次断网验收，检查浏览器中没有外部字体、CDN 或第三方统计请求。

<a id="s12"></a>

## 12. Web 交易终端与课堂演示

终端要让观众从同一个任务追到每笔采购、每次核销和最终账单。P0 全程断网可用，使用随包提供的本地图表资源、固定场景和合成推理。P1 可另外接入 OpenRouter 只读报价或显式启用自托管推理，两者独立开关。界面始终标明模拟资金、行情来源、推理模式和运行编号。

### 12.1 页面与组件

使用 React、TypeScript 和 Vite。按功能划分 `terminal`、`tasks`、`strategies`、`indices`、`control` 五个页面，共用一套连接管理器与只读数据视图。切页只换订阅和组件，不重启市场。当前合约、账户和选中的对象 ID 放入 URL，支持刷新恢复。服务端仍需校验访问范围。

| 页面 | 组件与操作 | 验收时能回答的问题 |
|---|---|---|
| 交易台 | 合约列表、K 线、十档深度、逐笔成交、下单面板、委托与持仓 | 谁在什么价格成交了多少手？还有多少可用？ |
| 任务中心 | 母单表单、预算进度、执行时间线、子单列表、推理回执 | 为什么选择这家供应商？资金和额度分别去了哪里？ |
| 策略监控 | 策略状态、目标与实际库存、买卖报价、保守估值盈亏、临期风险数量、决策记录 | 这次撤单由什么条件触发？ |
| 价格指数 | TPI 分项、固定工作负载、样本覆盖、报价时间、缺失标志 | 外部报价有没有变化？指数基准是什么？ |
| 场景控制 | 时钟、交易阶段、事件注入、关键时点快进、回放定位 | 冲击何时生效？同一事件如何重看？ |

主交易台顶栏固定展示北京时间、距到期时间、CLOB 或 FBA 状态、连接和最新序号。桌面端左列放合约列表，中间放图表和底部账户页签，右列放盘口及下单面板。窄屏按行情、订单、账户分页。涨跌同时使用颜色、符号和文字。禁止仅靠鼠标悬浮展示拒单原因。

- Lightweight Charts 绘制成交 K 线与成交量。内部保留 UTC `ts_ms`，图表边界转换为整秒，轴标签、十字光标和订单时间统一按 `Asia/Shanghai` 格式化。切周期时用服务端提供的桶边界，空桶留白。
- ECharts 展示累计深度、库存轨迹和 TPI。外部报价、内部成交、竞价指示价使用不同线型与单位，外部报价不写入成交历史。无成交时显示“暂无成交”，失效报价保留最后时间并标记过期。
- FBA 时将逐笔区替换为倒计时、累计供需、指示出清价、可成交量与未匹配量。无交叉时不显示虚构价格。出清后提供本轮汇总和个人分配明细。

### 12.2 下单与任务追溯

CLOB 的 LIMIT 表单可选 GTC、IOC、FOK，POST_ONLY 仅与允许挂单的限价设置组合。MARKET 强制 IOC 并要求填写买入最高价或卖出最低价。FBA 仅开放 LIMIT + BATCH。切换合约或阶段后清掉不兼容字段，停牌、到期、回放及数据未同步时禁用新单。撤单权限单独按服务端有效状态判断。

预览按整数计算。以 `FAST-202612` 买入 3 手、限价 98 ticks 为例，展示 3,000 IC，最大冻结 `3 × 98 × 100 = 29,400 u`，即 0.0294 虚拟元。卖出预览检查 `free_ic`，买入预览检查 `cash_free_u`。输入价格用十进制字符串解析，拒绝非整数跳动，不能自动浮点取整。每次意图只生成一个幂等键。超时先查原单，重试复用原键。等待回执期间避免重复提交，余额和持仓只随权威事件变更。撤单途中发生末笔成交时显示最终成交量及撤单结果。

任务详情支持从任务点进子单，从子单点进成交和账本分录，再返回推理回执。按序号展示策略观察到的可用报价、质量门槛、缓存预期、报价失效原因、成交成本及实际消耗。将现金已付、冻结、剩余预算与 IC 预留、核销、退回分开显示，已买额度被消费时不可再扣一次采购款。失败或部分完成也保留完整时间线。

### 12.3 同步与渲染

1. 建立 WebSocket，接收 subscribed 后暂存批次，再按 cut_seq 拉取同一运行和订阅范围的 REST 快照。用快照及其 `last_seq` 一次替换本地状态。
2. 逐批丢弃 `batch.last_seq <= local.last_seq` 的旧包。其余批次要求 `prev_seq == local.last_seq`，按序应用整个 `events` 后才推进水位。遇到间隙或部分重叠时重拉快照，不靠猜测补齐。
3. 重连、切换运行或回放定位时递增本地连接代号，忽略旧连接与旧请求的迟到结果。缓冲超过上限时放弃本轮同步并重新订阅。断线界面保留最后状态并显示数据时间。
4. 账本和订单事件逐条归并，图表每 100 毫秒最多绘制一次。逐笔列表保留最近 500 条，历史列表分页。组件卸载时解除监听并销毁图表，避免重复订阅。

### 12.4 五分钟课堂演示

| 时间 | 操作 | 观察点 |
|---|---|---|
| 0–1 分钟 | 载入固定场景，定位到 08:54，选中 FAST-202612，推进至 09:00 | 进入竞价、指示价变化、统一出清及进入连续交易 |
| 1–2 分钟 | 提交有预算与截止时间的合成代码评测任务，展开首张子单 | 采购、冻结、成交、推理预留与核销 |
| 2–3 分钟 | 对 PRO-202612 注入 PRICE_CUT，再触发 OUTAGE | 查看策略保留原路由、改价、切换或等待的实际原因 |
| 3–4 分钟 | 快进至月末，查看做市商和用户账户，再越过到期边界 | 核对剩余挂单、临期敞口、额度作废与账本守恒 |
| 4–5 分钟 | 回放至冲击前，按事件步进，打开同一成交或拒单 | 验证回放不重复发单、调用模型或扣费 |

控制台还需支持 DEADLINE_RUSH、RATE_LIMIT、WHALE_SWEEP、MODEL_LAUNCH。提交前展示目标、参数、触发时刻和影响范围，生效后在图上标记序号。快进必须处理途经的所有事件。课堂脚本使用冻结的场景配置和随机种子，验收检查执行路径及账本，不预设价格涨跌。

### 12.5 前端验收

用 Vitest 覆盖金额转换、跨日时间、批次去重和缺口重同步。用 Playwright 在桌面及窄屏跑通限价部分成交后撤余、竞价轮次切换、重复点击提交、断线恢复、任务超预算拒绝、单笔追溯和只读回放。另跑一次禁止公网访问的全流程，确认无远程字体、图表脚本或外部报价依赖。

<a id="s13"></a>

## 13. 测试与工程验收

以确定性样例、状态机性质和故障注入确保软件正确。所有余额断言使用整数相等。性能数值在目标机器实测，报告不得预填吞吐、收益或市场节省比例。

### 13.1 必测清单

| ID | 输入或故障 | 必须满足 |
|---|---|---|
| T01 | 3 手 @98，及费用边界 0、1、9、10、11 个缓存 Token | 冻结 29400 u，纯缓存调用依次收 0、1、1、1、2 IC |
| T02 | 同价先挂 A 卖 3 手、B 卖 3 手，再买 4 手 | 依次成交 A 3 手、B 1 手，B 剩 2，价位总量为 2 |
| T03 | §6.2 的两档连续竞价 | 交易额 48900 u，余单冻结 10000 u，撤后现金 31100 u |
| T04 | 只有 3 手卖盘，FOK 买 4 手，再 IOC 买 4 手 | FOK 不动簿和账。IOC 成交 3、撤余 1 |
| T05 | 卖一 96，POST_ONLY 买 96。MARKET 不填保护价 | 前者 POST_ONLY_CROSS，后者参数拒绝，均不冻结 |
| T06 | 买单遇他人 1 手后遇本人 2 手 | 普通单成交 1 后撤余，本人挂单原位保留。FOK 需全部成交时整单拒绝 |
| T07 | 替换单超余额、正常改单、终态重撤 | 失败时保留原单，成功时获得新排队时间，重撤不多退 |
| T08 | §5.3 出清及同档 5、3、2 分 6 手 | 统一价 8、量 4，另例比例为 3、2、1。边界档双侧分别测试 |
| T09 | FBA 无交叉、单侧为空、同侧多单、尝试反向下单 | 无成交时价格为 null，无虚构 K 线。反向拒绝且全部余量最终释放 |
| T10 | 08:55、09:00、任务截止恰逢出清、最后批次恰逢 T | 先撤旧单再切换，截止任务不参与出清，到期优先 |
| T11 | 10000 IC 同时卖 8 手并预留 3000 IC，调换顺序重跑 | 两个方向每次仅先提交者成功，总额不变 |
| T12 | 挂单、在途、到期和重复回执，按 §13.2 | 禁止旧资产复活，重复结算不增加消耗 |
| T13 | §7.6 task_mix 两档预算 | 29000 u 完成四项，27999 u 完成三项，最后一项不得突破预算 |
| T14 | 跨端点缓存、服务宕机、端点 TPM 归零 | 对候选给出拒绝原因，等待或切换，不能重复购买同一缺口 |
| T15 | 先 202 再超时重试、同键改数量、崩溃后重试 | 同键同内容只受理一次，异内容 409，按原 ID 可查 |
| T16 | 事务落盘前失败、已提交未应答、外部派发后重启 | 未提交状态不对外生效，已提交不丢，未知外部调用保持冻结 |
| T17 | 从头重放、快照恢复、损坏最新快照 | 业务状态摘要和首末成交一致，损坏时自动回退，有差异打印首个分歧 |
| T18 | §9 三笔成交、空桶、重复事件、跨日 | 成交额及 VWAP 正确，不累计两遍，分桶按上海自然日 |
| T19 | 快照与 WS 竞态、重复批次、缺失批次、越权订阅 | 能重拉同步，不在数据失真时下单，无跨账户泄漏 |
| T20 | `smoke_market` 到期、全程回放 | §8.6 最终现金与 IC 对账完全一致 |
| T21 | `market100` 给定种子跑两次、切换播放速度 | 同一输入版本得到同一核心摘要。初始每份合约 7690000 IC，100 户共 2000000000 u |
| T22 | 无网络启动、切到演示、触发冲击、回看任务 | 无外部依赖、无伪造成交、无浏览器未处理异常 |
| T23 | P1 供应商报价涨跌、陈旧快照、空成分、条件收费 | §9 的 70 ticks、120.0000 例通过，缺值与过期标志正确 |
| T24 | P1 自托管推理关闭、重复回执、超额 usage | 关闭时零外发，超额保留并转对账，重复回执至多结算一次 |
| T25 | 未授权撤他人委托、超大整数、负价、非法运行号 | 一律拒绝，日志无密钥，文件路径不能由用户输入任意拼接 |
| T26 | 临期、无盘口、现金不足、失去有效参考价 | 做市商停买、合法单边或停报，禁止自成交、透支、主动修改成交价 |

T21 的初始 IC 按 `24×160 + 16×200 + 6×70 + 3×70 + 20` 手逐项计算。配置或账户数量变动时创建独立场景版本，不改写既有 golden 值。

### 13.2 边界时序和性质测试

**到期用例。** 某账户总计 5000 IC。T−3 秒挂卖 2 手，T−2 秒内部调用预留 1500 IC 并确认已经派发，剩 1500 IC 可用。T 先撤单释放 2000，再将 3500 IC 计入 expired，保留 1500 IC 在途。T+2 秒收到实际 900 IC 的成功回执，累计 used=900、expired=4100、call=0、free=0。同一回执重复发送后不变。把第一次结果改为明确未执行，预期 used=0、expired=5000。

**属性测试。** 使用 Python 生成有界短序列，对照一个仅用于测试的顺序扫描簿。先固定 10 个种子，每个种子至少 500 条混合命令，失败时缩减到最小序列并保存为 JSONL。比较优先级、成交分配、撤余、冻结、到期、预算和零成交批次。对小规模 FBA 穷举候选价核验最优 key。对重复请求、同价 FIFO 和输入恰在时间边界的情况单列固定回归。测试参考实现不得复用生产撮合代码。

**恢复切点。** 依次在写命令前、写事件中、事务提交后、通知前、派发后、回执提交前注入故障。每个切点在独立临时目录运行，检查恢复后的命令号、资产总额、未处理 timer_id、已派发回执和幂等查询。回放期间网络调用计数必须为零。

### 13.3 性能与可观测性

- **内核基准**　Release、单线程、停用磁盘和 UI，预生成 100000 条固定混合输入。先预热 10000 条，明确是否计入统计。建议限价新增 50%、撤单 25%、IOC 20%、替换 5%，保存无效请求占比。FBA 另测 100、1000、10000 单的出清耗时。单独报告生成负载、绑定开销与撮合耗时。
- **端到端基准**　开启真实日志、HTTP、一个 WS 订阅者与 market100。测发出至提交、提交至前端可见的 p50、p95、p99，另列最大队列深度、处理命令/秒、成交/秒、常驻内存、文件大小、回放速度与断线重连次数。墙钟耗时用单调时钟，和虚拟时间分开。
- **课堂性能目标**　先确保市场连续推进，台上没有 UI 假死和资金错账。建议本机交互下单 p95 低于 200 ms，图表 5–10 次更新/秒，完整日历 fast-forward 争取 5 分钟内完成。上述为期望值，未达到时列设备信息和瓶颈，优先改显示节流与日志批量提交，不删除关键事件。
- **日志和指标**　按 `run_id、cmd_seq、seq、task_id、order_id、reservation_id` 关联结构化日志。展示 `command_queue_depth、journal_commit_ms、book_crossed、invariant_failures、reserved_ic、reconcile_pending、quote_age_ms、ws_resyncs`。严重错误要自动暂停并显示最后可靠水位。
- **业务绩效**　买入执行 VWAP 为总成交额除成交手数再除 tick_size_u。相对决策时基准的买入滑点为 `(VWAP/ref−1)×10000` bps，卖出反向，ref 缺失或为零时显示空值。消费利用率为 used_ic/issued_ic，过期率为 expired_ic/issued_ic，分母为零时不出比例。任务按时完成率分母只计已截止或已终止项，另列进行中。

<a id="s14"></a>

## 14. 里程碑与 Codex CLI 工作包

以“有一条真实可跑的路径”为每轮结束条件。未指定人数和工期，以下按依赖拆分，不把某个周数当作承诺。先让上游数据能流动，再美化看板。

| 包 | 依赖 | 实际产物 | 退出条件 |
|---|---|---|---|
| M0 仓库与契约 | 无 | 目录、构建、配置解析、DTO、测试框架、空日志迁移、CI | 新环境原生扩展可导入，YAML 与 SQL 可执行，完成 T01 |
| M1 连续现货 | M0 | 账户、分桶、分录、CLOB、撤改、STP、CLI golden | T02–T07、T11、T25 中的内核部分通过，可打印两档成交账单 |
| M2 事件日志与恢复 | M1 | sequencer、日历、运行目录、幂等、命令重放、状态摘要 | T15–T17 的本地部分通过，主进程重启后可重放 M1 |
| M3 集合竞价与过期 | M2 | FBA、分配、时段切换、预留原语、到期、smoke_market | T08–T12、T20 通过，重放结果一致 |
| M4 母单与消费 | M3 | DEADLINE、TWAP、预算、模拟调用、限流、账单与派发恢复 | T13–T16 完整通过，能解释一次换源和一次拒绝 |
| M5 多主体与行情 | M4 | market100、classroom、做市、预采购、冲击、盘口、K 线 | T18、T21、T26 通过，脱网完成一个计费周期 |
| M6 联调终端 | M2–M5 | REST、WS、五页 Web 交易终端、单笔追溯、控制台 | T19、T22、T25 完整通过，至此 P0 可交付 |
| M7 真实数据增强 | M6 | 可选报价采集、TPI、轨迹适配、自托管调用 | T23、T24 通过，禁用外网后仍能演示 P0 |
| M8 交付与答辩 | M6，若启用 P1 再依赖 M7 | 压测报告、离线包、可复现演示日志、README、讲解脚本 | 全部启用功能的测试通过，干净目录成功复演一次 |

### 14.1 建议逐轮提示词

**第二轮，M2 与 M3。**

```text
先读 docs/progress.md 和设计规格 §3–§6、§8.6、§11、§13。确认 M1 回归通过。
实现单写线程、虚拟时钟、事务日志、命令重放、FBA 和月末到期。对每一条时序冲突写固定测试。
交付 smoke_market 可重复运行命令。展示四个账户在竞价后、连续成交后、消费后、到期后的余额。
重启恢复并比较状态摘要。不要先写前端，不允许基于预期值直接篡改状态。
```

**第三轮，M4 与 M5。**

```text
按 §7、§8、§9.1–9.2 实现任务执行、模拟推理、库存预测、临期做市、冲击和行情投影。
先跑通 task_mix 的两档预算，再接入 market100。单独验证报价变化不会直接生成成交。
补齐重启时待处理任务、派发记录及计时器恢复，跑相关测试并记录一个可回放 run_id。
```

**第四轮，M6。**

```text
按 §10–§12 实现 API、交易台和任务链路。前端类型由 OpenAPI 生成，所有成交来自内核。
完成断网启动、断线重连、部分成交撤单、权限隔离和课堂脚本的浏览器验收。
输出启动命令、访问地址、数据来源，以及任务和账本对应截图或测试记录。
```

**第五轮，可选 M7 与最终 M8。**

```text
先用本地录制响应验证 §9 的映射、缺值、TPI 和缓存成本。默认保持外部数据和推理关闭。
若当前没有可用的授权自托管服务，保留适配器、模拟端点契约测试和未做真实联调的明确说明。
依照 §13–§15 做完整回归和实测压测，打包离线演示，检查没有密钥、私人数据或绝对机器路径。
最后写 README、运行手册、结果记录与五分钟答辩脚本，列出仍未实现的 P1/P2。
```

### 14.2 并行工作和降级顺序

- 若分组，交易内核负责人维护 §3–§6 和 C++ 测试。仿真负责人维护 §7–§9 与固定夹具。服务和终端负责人维护 §10–§12。先锁定样例事件与错误码，让浏览器可用录制的契约样例并行开发，最终必须切换到真实内核。
- 时间有限时依次放弃期货和 HJB、实网自托管联调、历史轨迹导入、PostgreSQL 投影、VWAP、复杂界面动效。保持双轨成交、任务核销、做市与回放的端到端链路。不能省略幂等、资产校验、超时对账和脱网演示。
- 每个版本保存 `docs/progress.md`。每行包括工作包、完成的测试 ID、测试命令、状态、已知限制和下一步。测试必须真实运行，缺依赖时记录未运行及原因。不要在测试或产品页面中硬编码期望价差、预设收益和仿真结论。

<a id="s15"></a>

## 15. 随仓库固化的场景、样例与提交清单

### 15.1 第一条可复现命令流

将本节存为 `fixtures/golden.jsonl`。文件是测试驱动的简写协议。`fund` 由初始化器在市场开放前执行，`at_ms` 取代外层命令的 ts_ms。固定在 CLOB_ONLY，禁用背景用户与定时策略。驱动按行序生成 command_id 与幂等键，用 `client_order_id` 找到撤单目标。普通交易不允许调用 fund。

```jsonl
{"op":"fund","account_id":"A","cash_u":0,"instrument_id":"FAST-202612","qty_ic":2000}
{"op":"fund","account_id":"B","cash_u":0,"instrument_id":"FAST-202612","qty_ic":3000}
{"op":"fund","account_id":"C","cash_u":80000,"instrument_id":"FAST-202612","qty_ic":0}
{"op":"place","at_ms":1796086801000,"account_id":"A","client_order_id":"a1","instrument_id":"FAST-202612","side":"SELL","type":"LIMIT","tif":"GTC","price_ticks":96,"qty_lots":2}
{"op":"place","at_ms":1796086801001,"account_id":"B","client_order_id":"b1","instrument_id":"FAST-202612","side":"SELL","type":"LIMIT","tif":"GTC","price_ticks":99,"qty_lots":3}
{"op":"place","at_ms":1796086801002,"account_id":"C","client_order_id":"c1","instrument_id":"FAST-202612","side":"BUY","type":"LIMIT","tif":"GTC","price_ticks":100,"qty_lots":6}
{"op":"cancel","at_ms":1796086801003,"account_id":"C","client_order_id":"c1"}
```

期望结果写入 `fixtures/golden.expected.json`。只比较下面字段，订单号和事件序号另由回放测试精确比较。

```json
{
  "trade_count": 2,
  "turnover_u": 48900,
  "trades": [{"px_ticks":96,"qty_lots":2},{"px_ticks":99,"qty_lots":3}],
  "accounts": {
    "A": {"cash_free_u":19200,"free_ic":0},
    "B": {"cash_free_u":29700,"free_ic":0},
    "C": {"cash_free_u":31100,"free_ic":5000}
  },
  "c1": {"status":"CANCELLED","filled_lots":5,"cancelled_lots":1,"leaves_lots":0},
  "open_orders": 0,
  "total_frozen_u": 0,
  "total_frozen_ic": 0
}
```

### 15.2 课堂场景的确定性准备

`classroom` 基于 market100，另增操作员可切换的模拟交易账户 `DEMO` 和脚本卖方 `DESK`。两者不参与 T21 的 market100 初始余额断言。DEMO 初始 20,000,000 u、0 IC，DESK 初始 0 u、每个合约各 60,000 IC。脚本只调用公开订单、任务与场景接口，不用后台直接划款。

| 时间或动作 | 计划输入 | 演示保障 |
|---|---|---|
| 12 月 1 日 08:54 | 暂停，保存初始锚点 | 观众可查看两个合约、余额和阶段倒计时 |
| 08:56:01 | DESK 提交 FAST 卖 3 手 @80，DEMO 提交 FAST 买 3 手 @95，均为 BATCH | 存在可交叉委托。允许背景用户竞争，最终量价由撮合确定 |
| 09:00:01 | DESK 在 FAST 发 20 手 @88、在 PRO 发 10 手 @360 的 GTC 卖单 | 给实际限价采购提供可见流动性，允许被其他合格买方先成交 |
| 09:01 附近 | 暂停并由演示者用 §10.3 模板提交任务，恢复后查询前几张子单 | 固定合成任务、透明可解释报价，不依赖外网 |
| 任务处理期间 | 对 PRO 降价 50%，再将一个 PRO 外部端点暂停 30 分钟 | 对比合格候选与拒绝原因。若任务已完成则创建第二个新任务，沿用模板时换 client_task_id 和未来截止时间 |
| 12 月 31 日 23:50 | 跳至临期，查看未用 IC、可消费上限、做市卖单与已冻结金额 | 逐事件推进，支持暂停、单步、从已验证快照进行只读定位 |
| T 后 | 检查核销、作废与未决项，选择冲击前一条命令回放 | 内核摘要相同，推理与交易副作用计数为零 |

`classroom-code-100` 含 100 条独立合成任务，每项冷输入 600、输出上限及实耗 100。单请求默认模拟服务时间 20 秒，可在课堂时钟中加速。FAST 与 PRO 都通过 7800 bps 门槛。外部 mock-fast、mock-pro 分别采用对应合约的初始替代成本，价格变化按场景规则传导。为展示缓存切换，可另载入 §7.4 的 warm-cache 微场景。展示前保存一个校验通过的完整 run 作为离线回放备用，并显式标记播放模式。

### 15.3 可选真实数据适配

- [OpenRouter 模型端点文档](https://openrouter.ai/docs/api/api-reference/endpoints/list-all-endpoints-for-a-model) 用于 P1 端点能力、报价和健康信息。适配器必须有响应样本的契约测试。外部 API 变动时只改适配层。
- [FreeInference Agentic Trace](https://huggingface.co/datasets/harvardMadsys/freeinference_agentic_trace) 用于采样请求时间、匿名账户、模型与用量。优先取小时间分区。检查未缓存输入与缓存拆分、重复请求和嵌套工具调用。将真实时间平移到仿真日期，保留时间差并校验范围。跨周 ID 连续性未确认时按会话生成模拟参与者。不得从使用量反推出真实投标价格。
- [xRouteBench](https://huggingface.co/datasets/ulab-ai/xRouteBench) 可按模型、任务类型聚合能力与用量，作为合成评分表来源。模型名称映射缺失时保持未知，不虚构真实供应商能力。与轨迹数据独立校准，不按不相干的行号连接。
- [SWE-Router](https://arxiv.org/abs/2607.00053) 可为后续升级模型、重试或任务拆分提供参考。首版按固定规则执行即可。
- 所有外部来源都保留授权范围、来源 URL、获取时间、内容摘要、字段映射和派生配置版本。演示包默认只分发自行生成的夹具，外部样本在许可允许时才打包。不得收集真实用户的私有提示词。

### 15.4 最终提交核对

- [ ] README 给出适用平台、依赖、全新安装、脱网启动、重置、回放和测试命令。
- [ ] 设计文档、运行配置、OpenAPI、前端字段和核心事件枚举一致。
- [ ] 一份可现场操作的 classroom、一份只读备用回放、四个小型回归场景 golden、smoke_market、task_mix、warm-cache 均可独立加载。
- [ ] 一张订单可以从委托查到每笔成交及分录。一笔任务可以解释预算去哪了、还剩多少额度、为什么选择当前端点。
- [ ] 报告附带测试编号、命令、设备、版本、实测性能、运行号、状态摘要、已知限制和未启用能力。
- [ ] 代码仓库不含密钥、个人账号、私人模型请求或大体积原始数据。网络关闭仍可展示所有 P0 功能。
- [ ] 演示结束时能回答三个问题。价格由哪些订单形成？同一份 IC 如何避免既卖出又消费？如果现在重启，如何证明没有重复成交或重复扣费？
