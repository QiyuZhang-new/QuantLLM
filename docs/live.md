# TokenX 真实推理与额度交割

## 开发总结

本文介绍原有单卖家 `make paper` 流程。新版的 [多卖方竞价与跨模型采购](market-demo.md) 提供独立的 `make market-demo` 本机模拟入口和 `make paper-market` 授权网关入口。两者都沿用下文的挂单、预留、后台派发、结算和恢复机制。真实网关的历史验收记录仅对应原单模型版本。

`paper_live` 是使用真实时间的本地课堂现货市场。每次生成都需要明确确认，可能消耗上游账号权益。交易资金、初始发行的 IC 和盘口报价都是虚拟值。挂牌数量不代表账号套餐的可用余量。TokenX 不读取上游账号凭据，也不修改或重启 my-api。

- 服务端通过 `GET /v1/models` 建立合约目录，保留完整模型 ID。默认优先列出目录里存在的 `qoder/deepseek-v4-flash`、`qoder/qwen3.8-flash`，再列出 `workbuddy/` 和 `trae/`。目录不保证账号有生成权限，不做批量试调用。
- 合约按上海时区自然月生效，ID 由模型 ID 的稳定摘要和年月组成。月末按原内核规则撤单和作废，跨月在途推理可结算，多余冻结额转入到期桶。新月重启 `make paper` 打开新市场。
- SELLER 每种模型初始有 100 手，以 100 ticks/手提交 GTC 卖单。BUYER 初始 100,000,000 虚拟 u、0 IC。每手 1,000 IC，每 tick 为 100 u/手。1,000,000 u 等于 1 虚拟元。每户挂单上限至少容纳全部初始合约。
- `TaskExecutionManager` 和 `SmartRouter` 计算缺额、整手数及逐档成本。在单写锁内重新检查资金与深度，按档发送受保护的 IOC 子单。已知深度、资金或价格不满足要求时不买入。若撮合中发生自成交保护等导致部分成交，保留实际成交持仓，结束本次任务，绝不派发。
- HTTP 在有并发限制的后台线程执行。只有 `ReserveCall` 冻结成功且 `MarkDispatched` 与 outbox 的 `SENDING` 同一事务提交后才会派发。C++ 复式账本以 `INTERNAL` 结算，`charged_u=0`，现金只在场内成交时支付。
- 入口限本机回环地址。SIM、场景机器人、历史回放和普通 `serve` 不加载真实推理配置。浏览器无权指定 URL、密钥或未挂牌的模型。生成结果以纯文本显示，不执行代码，也不把模型返回的工具调用交给执行器。

## 启动

要求 Python 3.9+、C++20 编译器和 make。项目沿用标准库，自动化测试只访问本机假网关或 Mock。运行 HTTP 测试需要允许绑定 127.0.0.1 的临时端口。

```bash
make bootstrap
make test-live-local
make test
```

### 在这台 Mac 上通过个人服务器调用

```bash
export TOKENX_SSH_HOST=zqy-ubuntu-server
make doctor
make paper
```

`make doctor` 只查询模型，不发生成请求。SSH 使用已有别名和非交互认证，禁用转发，远端需有 Python 3。请求体经 SSH 标准输入传入，只有固定的 HTTP 适配代码进入远端命令行。远端直接访问 `http://127.0.0.1:8787/v1`，仅选取 `/home/zqy/my-api/data/secrets.json` 的 `apiKey` 字段用于 Bearer 认证。统一中转密钥留在服务器，多个模型共用同一认证。SSH 模式请清除 `TOKENX_API_KEY` 和自定义 `TOKENX_BASE_URL`。

### 同机、已有 SSH 隧道或独立兼容服务

以下变量从进程环境读取，项目不会自动加载 `.env`。可参考 [环境变量示例](../.env.example)。请通过本机安全配置注入密钥，不要写入命令行参数、项目文件、截图或浏览器。

| 环境变量 | 用途 |
| --- | --- |
| `TOKENX_SSH_HOST` | 同机或已有隧道时不设置。设置后使用上文的服务器本机认证 |
| `TOKENX_BASE_URL` | 默认 `http://127.0.0.1:8787/v1`。已有隧道可指定其本地转发端口。独立服务使用 HTTPS，明文 HTTP 仅支持回环主机 |
| `TOKENX_API_KEY` | 直连时优先使用。仅在默认本机地址且未提供该变量时读取本机 my-api 的 apiKey。更改地址不会转发文件中的密钥 |
| `TOKENX_MODEL_ID` | 可指定一个授权模型的完整 ID，包括其他兼容服务的模型。必须出现在该服务返回的模型目录中 |
| `TOKENX_TIMEOUT` | 每次 HTTP 请求默认 60 秒，取值大于 0 且不超过 300 秒。SSH 进程另留 10 秒连接余量 |
| `TOKENX_PAPER_RUN` | 默认 `paper-YYYYMM`，同月同名重启恢复原账本。切换服务、新增模型或需要独立课堂初值时使用新的运行 ID |

同机部署清除 `TOKENX_SSH_HOST` 后，直接执行 `make doctor` 和 `make paper`。已有隧道需提供对应本地地址及独立注入的中转密钥。不要开放公网端口。兼容服务需支持带 Bearer 的模型列表及非流式 Chat Completions，输出上限通过 `max_tokens` 传递。不会跟随重定向、切换模型或重试 POST。

启动时重新查询目录，原运行保留已发行的合约和交易记录，只允许调用仍在目录内的模型。若此时网关不可用，可先用下文的 `check` 和 `replay` 离线核对。每个 PAPER 运行仅允许一个写进程。

## 一分钟课堂演示

先启动 `make paper`，用启动终端的本地 `trader` 凭据登录 [真实推理工作区](http://127.0.0.1:8000/?page=live)。需要切换 SELLER 查看挂单或处理对账时使用 `operator`。本地角色凭据与上游认证相互独立。

1. **0–10 秒**　选择本次目录中可用的模型，查看 BUYER 的持仓与卖一价格。新市场初始可用 IC 为零。
2. **10–25 秒**　输入「只回复 TOKENX_OK」，预算填 100000 虚拟 u，最高价填 100 ticks/手，输出上限填 64。勾选自动买入，点击估算。此步不采购也不调用上游。
3. **25–40 秒**　核对预计成本后，若已获授权，点击一次「确认采购并调用一次」。沿时间线查看采购、成交、冻结和推理。用户最终价格和预算是硬限制，估算时的盘口不会锁定。
4. **40–60 秒**　查看回答、成交编号、实际输入、缓存、输出、释放和剩余持仓。用任务中心核对买单与分录。上游延迟可能超过一分钟，此时只查询原任务。无需再次消费权益的课堂展示可直接使用下文的验收账本和回放。

## 计量、权限与异常处理

输入按 UTF-8 字节数加 1,024 tokens 的消息与网关开销余量进行冷缓存估算。该值是预留假设，不能保证覆盖所有上游隐含上下文。预留 IC 为估计输入加四倍输出上限。未报告缓存明细时，页面标为未报告，按全部冷输入计量。实际核销采用原有 meter-v1 规则，一次向上取整。

```text
未缓存输入 = 总输入 − 缓存命中
核销 IC = ceil((10 × 未缓存输入 + 缓存命中 + 40 × 输出) / 10)
```

输出使用上游报告的总数，不再叠加其中的推理 tokens。网关返回的 `usage.credit` 单独展示，单位是上游权益。没有提供费用时显示未报告，虚拟成交价和 IC 均不能推算实际扣款。

| 情况 | 处理 |
| --- | --- |
| 成功且计量有效 | `SettleCall` 核销并释放差额，outbox 变为 `SETTLED` |
| 明确拒绝，如 HTTP 429 | `FailCall` 释放预留，已买入额度留在持仓，绝不自动重试 |
| 超时、断连、重定向、服务端异常、缺失或估算用量、矛盾或越界计量 | 保持冻结，进入 `PENDING_RECONCILIATION`，outbox 为 `RECONCILE` |
| 重启发现 `PENDING` | 尚未派发，释放冻结，不生成 |
| 重启发现 `SENDING` | 无法确定远端是否执行，转人工对账，不补发 |
| 相同用户、运行和幂等键 | 请求一致时返回原任务，内容变化返回 409。网络无法保证跨系统绝对只执行一次 |

对账时由 operator 选择 BUYER，在「真实推理」底部选取待对账任务，按模型、时间和用量核实上游记录。核实后输入不超过预留的 IC 数并确认，调用 `ReconcileCall`。只有确认未执行时才填 0。证据不足或实际用量超过预留且未核实处理方式时保持冻结。对账不会再调用模型。

TokenX 只持久化幂等指纹、任务与成交数据、计量和脱敏状态。私有消息不落盘，回答只在本进程内存中保留最近 32 份，限发起者身份查看。重启和回放不会恢复文本。上游服务按照其自身规则处理接收到的内容。

### HTTP 接口

路径前缀为 `/api/v1/runs/{run_id}/live`。仅 BUYER 的 trader 和 operator 可用。沿用 TokenX 会话及 CSRF 或本机角色 Bearer 认证。所有 POST 要求 `Idempotency-Key`。浏览器的调用确认与每一笔请求绑定。

| 方法与相对路径 | 作用 |
| --- | --- |
| GET 根路径 | 模型、合约、持仓、卖盘、近期任务和待对账任务 |
| POST `/estimate` | 提交 `instrument_id`、`prompt`、`budget_u`、`max_price_ticks`、`output_cap`、`auto_buy`。消息最多 32,768 UTF-8 字节，输出上限为 1–8,192 tokens |
| POST `/calls` | 在估算字段上添加 `confirm_live=true`。读取返回的 `task_id`，已派发时 HTTP 202，业务结果以 `state` 为准 |
| GET `/calls/{task_id}` | 轮询任务、实际成交、冻结、回答及核销结果 |
| POST `/calls/{task_id}/reconcile` | 仅 operator，提交 `confirmed=true` 与整数 `used_ic` |

### 库存试算和转售

路径前缀仍为 `/api/v1/runs/{run_id}/live`。沿用 BUYER 的 trader 或 operator 身份、会话 CSRF 校验和 `Idempotency-Key`。请求不能指定卖方账户、网关或密钥。完整字段见 [OpenAPI](openapi.json)。

1. `POST /inventory/quote` 提交下列字段。合约和任务必须来自本运行中 BUYER 已按 INTERNAL 核销的同一笔调用。省略 `next_request` 时直接使用已记录的 `reserved_ic`。可选 `next_request` 只接受 `prompt` 和 `output_cap`，用已有估算器计算新预留量，正文不落盘。试算仅在内存保存报价摘要，不记交易事件，不预调用。

```json
{
  "instrument_id": "<交割返回的 instrument_id>",
  "task_id": "<交割返回的 task_id>",
  "p_bps": 2000,
  "safety_ic": 0,
  "min_price_ticks": 80,
  "max_price_ticks": 160,
  "budget_u": 30000
}
```

2. `plans` 从保留行开始，包含各档回款、可用余量、补仓手数与成本、未满足约束的原因。`expected_net_x10000` 和 `vs_hold_x10000` 均除以 10,000 得虚拟 u，后者为该行期望净支出减保留行的期望净支出，负值代表少花。不可比时为 null。`recommended_lots` 为 0 表示保留，为 null 表示无可行方案。保留不发订单，也不需要确认接口。
3. `POST /inventory/confirm` 原样重传试算字段，再加 `quote_id`、`sell_lots`、`min_proceeds_u` 和 `confirm_sale: true`。手数必须为正并对应一条可行方案，最低总回款必须等于该行的 `proceeds_u`，最低单价必须与试算一致。选择可与推荐不同。成交由一张 `LIMIT FOK` 完成，卖出不调用模型。返回 `order_id`、`trades`、`proceeds_u`、`remaining_ic`、`cash_free_u`、`net_u` 和脱敏决策。每个已核销任务最多成功转售一次。
4. 报价默认有效 120 秒，最晚至本合约到期。未确认的报价限内存 256 份，重启失效。在单写锁中先查已提交的幂等记录，再重算余额、可成交队列和全部方案。报价失效返回 HTTP 409 `REQUOTE_REQUIRED`，用 `details.quote` 更新界面，再由用户选择。重复发送已成交请求时沿用原键和原参数，重启后也能取回当时的回执。同键异参返回 409 `IDEMPOTENCY_CONFLICT`。
5. `GET /calls/{task_id}` 的 `inventory_sale` 是这笔转售当时的凭证，`flows` 是 BUYER 在该月度合约上的最新累计流量，含手动成交。后续调用仍按原流程独立确认。若需相同模型，把候选集限制为原合约，或使用「指定模型」。

仅在 `market-demo` 且 operator 登录时，`POST /actions` 可提交 `action=INVENTORY_BID` 和 A 的 `instrument_id`。模拟 A 完成交割后才可触发。该操作从课堂配置读取价量，提交 WHALE 的 GTC 限价买单，全盘仅触发一次。真实 PAPER 禁用这组课堂操作。网页没有到期快进入口。

## 原单模型验收记录

2026-12-21 在 macOS 上运行。离线测试共 32 组通过，其中 11 组使用回环假网关，覆盖部分成交、并发冻结、幂等、权限、超时、断连、429、异常 usage、写盘失败、跨月在途结算和恢复。无头 Chrome 在本地假网关完成登录至核销流程，含脚本标签的回答按纯文本展示，切换观察者会清空回答。

通过 SSH 在 zqy-ubuntu-server 上查询到 115 个符合筛选条件的目录项，包含两个 Qoder 候选。仅向 `qoder/qwen3.8-flash` 发送了 1 次生成 POST，输出上限 64 tokens，回答匹配 `TOKENX_OK`。其他模型未做生成验证。

| 核对项 | 实测结果 |
| --- | --- |
| 合约与成交 | `TXF250F11E65-202612`，`t-00000001`，BUYER 向 SELLER 买入 2 手 × 100 ticks |
| 虚拟成交额 | 20,000 u，调用额外扣款 0 u |
| 预留与用量 | 冻结 1,299 IC。输入 66、缓存 0、输出 30 tokens |
| 交割 | 核销 186 IC，释放 1,113 IC，BUYER 剩余可用 1,814 IC，调用冻结 0 IC |
| 守恒 | SELLER 挂单冻结 98,000 IC，合计 100,000 IC。全场现金 100,000,000 u。上游费用未报告 |
| 日志与恢复 | 11 条命令，41 条事件。outbox 已结算，无待对账。创世回放与快照恢复摘要一致 |

本机实测日志保存在被 Git 忽略的 `var/runs/`。以下检查只读本地账本，不生成内容。

```bash
RUN=smoke-59c587729f74401f9f9e94db6e185f62
PYTHONPATH=src python3 -m tokenx.cli replay --run-id "$RUN" --verify
PYTHONPATH=src python3 -m tokenx.cli check --run-id "$RUN"
```

状态摘要为 `2804f3f74a82ad4cae98fe21b331d83336404af4f732bddf11b6dc9fea7ff3ec`。

以下命令仅供另一次获得授权的实测使用。每次运行会创建独立账本并尝试一次全新的真实生成。它只接受本机 my-api 地址或指定服务器 SSH 模式，必须发现候选模型才会继续。未传确认参数时直接退出。

```bash
TOKENX_SSH_HOST=zqy-ubuntu-server TOKENX_MODEL_ID=qoder/qwen3.8-flash make live-smoke CONFIRM_LIVE=1
```
