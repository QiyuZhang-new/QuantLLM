# TokenX 架构决策与环境适配记录 (`docs/decisions.md`)

本文记录实现过程中对照 [TokenX-Design.md](../TokenX-Design.md) 所做的工程适配、原因、受影响范围、迁移路径及对应测试。

## D1. 原生 C++20 绑定采用 CPython C-API (`tokenx._core`) 替代 pybind11

- **原因**：本机离线沙盒环境具备 Apple Clang 21 (`-std=c++20`) 与 Python 3.9 C Headers (`Python.h`)，但未预装 `pybind11` 与 `cmake`。
- **实现方式**：保留了完整的纯 C++20 单写内核 (`core/include/tokenx/*.hpp`、`core/src/*.cpp`) 及 `CMakeLists.txt`（支持标准 CMake + CTest 构建），绑定层 `core/bindings/module.cpp` 直接使用 CPython C-API 编译为 `src/tokenx/_core*.so`，在进入 `Engine::apply` / `snapshot_json` / `state_digest` 时严格通过 `Py_BEGIN_ALLOW_THREADS` 释放 GIL，并在边界做强类型与 `MAX_SAFE_INT` 溢出校验。
- **受影响接口**：无外部协议影响；Python 侧统一导入 `tokenx._core.Engine`。
- **迁移办法**：若在配备 CMake + pybind11 的 Linux/WSL2 环境中构建，可直接用 `CMakeLists.txt` 编译，或在 `module.cpp` 外加 pybind11 包装。
- **新增测试**：`core/tests/test_core.cpp` + `tests/test_core_unit.py` + `tests/test_property.py`（10 种子 × 520 混合命令对照独立参考簿）。

## D2. 零外部依赖 HTTP/1.1 + RFC 6455 WebSocket 服务端与严格 YAML 解析器

- **原因**：满足“克隆即可断网运行默认场景、不要求公网安装依赖或模型密钥”的要求；当前系统 Python 仅含标准库（含 `sqlite3 3.51`、`zoneinfo`、`decimal`、`http.server`）。
- **实现方式**：
  - `src/tokenx/config.py` 实现零依赖严格 YAML 子集解析器，拒绝未知字段、重复 ID 和非零 `fee_bps`，并计算规范 JSON SHA-256 配置摘要。
  - `src/tokenx/api/server.py` 与 `src/tokenx/api/ws.py` 使用 Python 标准库实现完整 §10.2 HTTP REST 路由、同源 `HttpOnly; SameSite=Strict` Cookie 会话 + CSRF + Bearer 认证、三级 RBAC (`observer`/`trader`/`operator`)、`Idempotency-Key` 持久化去重与 409 指纹冲突检测，以及完整 RFC 6455 WebSocket（支持 `subscribe`、`cut_seq` 10s 快照固定、`prev_seq`/`last_seq` 批次连续性、15s/45s 心跳、256 批 / 4 MiB 背压 `resync_required`）。
  - `src/tokenx/schemas/models.py` 提供严格请求体校验与 OpenAPI 3.1 规范导出 (`docs/openapi.json`)。
- **迁移办法**：所有业务与存储逻辑位于 `runtime/`、`execution/`、`storage/`、`data/`，与 HTTP 传输层解耦，随时可挂接 FastAPI/Uvicorn 路由壳。
- **新增测试**：`tests/test_api_ws_e2e.py`（真实本机回环 HTTP + RFC 6455 WebSocket 联调验收 T19、T22、T25）。

## D3. 零 CDN 离线五页 Web 交易终端 (`web/dist/`)

- **原因**：离线沙盒无 `node`/`npm` 运行条件，且课堂验收要求 100% 断网无外部字体、CDN 或脚本请求。
- **实现方式**：在 `web/dist/` 实现模块化 ES2020 + HTML5 Canvas 的五页完整交易终端（`交易台`、`任务中心`、`策略监控`、`价格指数`、`场景控制`），包含 K 线 + 成交量 + 外部参考价虚线叠加图、累计深度图、做市库存轨迹图、TPI 指数趋势图、BigInt 整数下单预览、`cut_seq` + `prev_seq` 严格同步客户端和全链路因果追溯弹窗。所有数据均由真实 C++20 内核经 REST/WS 提供。
- **新增测试**：`tests/test_api_ws_e2e.py` 校验所有静态资产可正常服务且正则表达式 `https?://` 命中数为 0。

## D4. 任务路由预算评估与被动 GTC 挂单释放

- **原因**：在 T13 `task_mix` 验收中发现：当任务已挂出被动 GTC 买单占用 `committed_u` 后，临近截止（剩余 ≤15 分钟）重新评估候选路径时，若直接拿扣除 `committed_u` 后的 `budget_left_u` 过滤所有路由，会导致路由器误判预算不足而跳过撤旧 GTC 挂单与外部兜底。
- **实现方式**：在 `src/tokenx/execution/planner.py` 中，路径比较阶段将本任务可撤销的被动 GTC 冻结额计入路由比较预算，并在进入 15 分钟升级窗口时优先撤销未成交 GTC 挂单、立即在下一毫秒重新规划；真实下单和外部预留仍严格遵守内核硬上限 `spent_u + committed_u <= budget_u`。
- **新增测试**：`tests/test_tasks_execution.py` 验证 `task_mix` 29,000 u（完成 4 项）与 27,999 u（完成 3 项，第 4 项严格拦截）。
