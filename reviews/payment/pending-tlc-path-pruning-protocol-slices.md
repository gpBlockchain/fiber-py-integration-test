# 在途 TLC 计数衰减与路径剪枝扩展协议切片用例

## 导读

- **这个改动要做什么**：在 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 解决寻路阶段因在途付款（TLC）笔数过多提前剪枝唯一可用路径的基础上，补齐 [nervosnetwork/fiber-py-integration-test#171](https://github.com/nervosnetwork/fiber-py-integration-test/pull/171) 暂未展开的扩展协议与资产切片：跳板转发、私有末跳路径提示、三节点自付款环路、自定义代币通道，以及高在途非满槽并行通道下的跨通道多路径分片付款。
- **行为变化**：
  - 改动前（影响 `v0.10.1`、`v0.11.0-rc2` 及 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 合入父提交 `5a890875` 之前的 `develop` 版本）：上述扩展路径均经过同一寻路评估流程，单通道达到 90 笔在途（或三节点环路中的两跳搜索段达到每跳 30 笔）即触发概率下限误剪枝并报无路可走；并行双通道各挂起超过 90 笔但仍有空槽和余额时，跨通道多路径分片同样因两条候选边均被剪枝而失败。
  - 改动后（适用于包含 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 最终合入提交 `95f7a8025fe4b109ccf4d55b84c8400373695b29` 的 `develop` 及后续发布版本）：概率下限仅检查纯历史概率，在途计数衰减仅作用于选路距离惩罚且不再跨跳重复叠乘。跳板转发、私有末跳提示、三节点自付款环路与自定义代币通道均可并发锁定至通道默认上限 125 笔并正常释放补发，并行高负载通道在超过 90 笔后仍可完成跨通道多路径分片。
- **最怕出什么问题**：跳板外层或中继转发寻路、私有路径提示入口、自付款环路入口或自定义代币通道仍提前在 30/90 笔处被剪枝；第 126 笔满槽拒收破坏既有 125 笔持单或触发强关；结算/取消释放后槽位或余额、转发费不守恒；两条并行通道均超 90 笔但未满槽时跨通道多路径分片仍报找不到路或账本错乱。
- **能测到什么**：在本地隔离 devnet 上使用未修改的 `release` 构型节点和公开 JSON-RPC，独立验证跳板转发 125 笔、私有末跳路径提示 125 笔、三节点自付款环路 125 笔、自定义代币通道 125 笔（均含第 126 笔满槽安全拒绝与结 1 取 1 补发 2 笔的多视角守恒），以及并行双通道均 95 笔在途下强制跨通道多路径分片成功。
- **测不到的**：
  - 指数 500 封顶（`499`/`500`/`501`/`1000` 平台期）、精确历史概率阈值（`0.009999`/`0.01`）、128 位距离溢出、`usize` 计数溢出、双向合并计数精确距离差值与 `wasm32` 目标：属纯内部实现边界，不需向普通用户暴露；按 [nervosnetwork/fiber-py-integration-test#172](https://github.com/nervosnetwork/fiber-py-integration-test/pull/172) 核查，上游 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886)（含 commit `d9512640`）已在 `crates/fiber-lib/src/fiber/tests/graph.rs` 中补齐全部 7 项双目标（native + `wasm32`）单测且 CI 绿灯。
  - 直连/两跳/三跳菱形、并行对称分流、费用权衡、并发突发、协作/强关链上结算、双向 250 笔、非对称协商上限与重启恢复：已由 [nervosnetwork/fiber-py-integration-test#171](https://github.com/nervosnetwork/fiber-py-integration-test/pull/171) 覆盖，本批不重复建设。
  - 满 125 槽后第 126 笔返回具体满槽错误而非 `no path found` 且不污染历史记忆：属面向用户的既有可观测能力缺口，已由 [nervosnetwork/fiber#1891](https://github.com/nervosnetwork/fiber/issues/1891) / [nervosnetwork/fiber#1904](https://github.com/nervosnetwork/fiber/pull/1904) 与 [nervosnetwork/fiber-py-integration-test#174](https://github.com/nervosnetwork/fiber-py-integration-test/pull/174) 专门跟进；本批对第 126 笔仅断言安全不变量（有限时间内失败、原 125 笔无损、无强关、新发票保持 `Open`），以同时兼容 `#1904` 合入前后行为。

依据：[nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886)（合入 commit `95f7a8025fe4b109ccf4d55b84c8400373695b29`，父提交 `5a890875`）、[nervosnetwork/fiber#1875](https://github.com/nervosnetwork/fiber/issues/1875)、[nervosnetwork/fiber-py-integration-test#171](https://github.com/nervosnetwork/fiber-py-integration-test/pull/171)、[nervosnetwork/fiber-py-integration-test#172](https://github.com/nervosnetwork/fiber-py-integration-test/pull/172)、[nervosnetwork/acceptance-internal#1848](https://github.com/nervosnetwork/acceptance-internal/issues/1848)；源码核查：`crates/fiber-lib/src/fiber/graph.rs`（`eval_and_update`、`find_trampoline_route`、`inner_find_path`、`adjust_target_for_route_self`）、`crates/fiber-lib/src/fiber/payment.rs`（`build_payment_routes`、`SendPaymentData::new`）。

## 需要你决定

无

## 用例

公共约定：
- **环境与角色**：每条用例继承 `FiberTest`（独立 Fiber 节点与数据目录，避免 `PaymentHistory` 与内存态 `GraphChannelStat` 跨用例污染），使用未修改的 `release` 构型 `fnn`（`FiberConfigPath.CURRENT_DEV`）与 CKB `v0.210.0` devnet，无需额外环境变量。测试类采用独立端口段并按方法单调递增节点端口，避免 Linux 下 `tentacle 0.7.8` 跨用例复用端口触发 `TIME_WAIT` 冲突。
- **观察与余额口径**：全部 RPC 调用使用单次尝试客户端（`try_count = 1`），不依赖 debug-only `get_payment.routers`。开通道就绪后记录各参与方通道快照 `L0`/`R0`；锁定与释放后独立断言全部参与方（双端 / 四视角 / 六视角）的 `state == ChannelReady`、排除 `RemoveAckConfirmed` 后的活跃 `Committed` TLC 哈希集合、`local_balance`、`remote_balance`、`offered_tlc_balance`、`received_tlc_balance`、`get_payment`、`get_invoice` 及无 `shutdown_transaction_hash`/`failure_detail` 与无额外关闭通道。
- **独立手续费与等待上限**：单跳转发费按 `(amount * rate + 999_999) // 1_000_000` 逐跳反向独立计算（`1 CKB = 100_000_000 shannon`，默认 `rate = 1000` ppm 时单跳费 `100_000 shannon`）；跳板路由受默认 `max_fee_rate = 5/1000` 约束，预算取 `500_000 shannon`（`0.005 CKB`）。通道就绪上限 `120s`，125 笔批量锁定上限 `180s`，单笔终态/结算/取消上限 `60s`。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `PCR-19` | - [x] `A --public(1,200 CKB)--> B(trampoline) --private(1,200 CKB)--> C`（默认上限 125）：`C` 建 125 张 `allow_trampoline_routing=true` 的 `1 CKB` 持单发票，`A` 指定 `trampoline_hops=[B]`、`max_fee_amount=0.005 CKB` 连续锁定 125 笔；随后测第 126 笔；最后 `C` 结 1 取 1、`A` 补发 2 笔（预计 1–2 分钟，上限 5 分钟） | **125 笔阶段**：`A` 全部 `Inflight`、`C` 全部 `Received`，`A-B` 双端锁定 125 条（在途 `125 * 1.005 CKB`）、`B-C` 双端锁定 125 条（在途 `125 CKB`），三端四视角均 `ChannelReady` 且基线余额未变。**第 126 笔阶段**：`60s` 内 `Failed` 或同步 RPC 拒收，`C` 第 126 张发票保持 `Open`，原 125 笔无损无强关。**释放补发阶段**：结/取终态匹配，补发 2 笔后四视角恢复 125 条，`A-B` 永久转移 `1.005 CKB` 至 `B`、`B-C` 永久转移 `1 CKB` 至 `C`（`B` 净赚 `0.005 CKB`） | 跳板外层或中继转发寻路仍在 90 笔处剪枝；或跳板满槽与释槽导致漏槽或错账 | P1 |
| `PCR-20` | - [x] `A --public(1,000 CKB)--> B --private(1,000 CKB)--> C`（`A` 图仅含 `A-B`）：`A` 携带 `B-C` 的 `hop_hints` 连续向 `C` 锁定 125 笔 `1 CKB` 持单；随后测第 126 笔；最后 `C` 结 1 取 1、`A` 补发 2 笔（预计 1–2 分钟，上限 5 分钟） | **125 笔阶段**：`A` 仅凭 `hop_hints` 路由在 `A-B`（在途 `125 * (1 CKB + fee)`）与私有 `B-C`（在途 `125 CKB`）四视角全部锁定 125 条活跃 `Committed` TLC、`A` 全部 `Inflight`、`C` 全部 `Received`。**第 126 笔阶段**：`60s` 内 `Failed` 或同步 RPC 拒收，`C` 第 126 张发票 `Open`，原 125 笔无损。**释放补发阶段**：四视角恢复 125 条，`A-B` 净转 `1 CKB + fee` 至 `B`、`B-C` 净转 `1 CKB` 至 `C`，无强关 | 私有末跳 `hop_hints` 经寻路评估时仍在 90 笔处剪枝；或释放后槽位与转发费不守恒 | P1 |
| `PCR-21` | - [x] `A -> B -> C -> A` 三节点公开环路（各 `1,000 CKB`，默认费率 `1,000` ppm）：`A` 自建 125 张 `1 CKB` 持单发票并以 `allow_self_payment=true` 连续自付 125 笔（跨旧两跳 30 笔阈值）；随后测第 126 笔；最后 `A` 结 1 取 1 并补发 2 笔（预计 1–2 分钟，上限 5 分钟） | **125 笔阶段**：125 笔在 `A` 均 `Inflight` 且发票 `Received`，`A-B`/`B-C`/`C-A` 三条通道六视角均锁定 125 条活跃 `Committed` TLC 且各跳在途金额匹配独立反向费率公式。**第 126 笔阶段**：`60s` 内 `Failed` 或同步 RPC 拒收，`A` 第 126 张发票 `Open`，原 125 笔无损。**释放补发阶段**：六视角恢复 125 条，结算笔使 `B` 与 `C` 各自净赚对应转发费、`A` 净支出两跳手续费之和，取消笔不扣款，无强关 | 自付款环路内部两跳寻路仍在 30 笔或 90 笔处被提前剪枝；或环路释槽错账 | P1 |
| `PCR-22` | - [x] `A - B` 单条 xUDT 公开通道（`1,000 * 10^8` 基础单位）：`B` 建 125 张 `1 * 10^8` xUDT 持单发票，`A` 连续锁定 125 笔；随后测第 126 笔；最后 `B` 结 1 取 1、`A` 补发 2 笔（预计 1–2 分钟，上限 5 分钟） | **125 笔阶段**：`A` 全部 `Inflight`、`B` 全部 `Received`，双端活跃 `Committed` TLC 各 125 条、在途 xUDT 余额各 `125 * 10^8`、基线 UDT 余额不变。**第 126 笔阶段**：`60s` 内 `Failed` 或同步 RPC 拒收，`B` 第 126 张发票 `Open`，原 125 笔无损。**释放补发阶段**：双端恢复 125 条，仅已结算的 `1 * 10^8` xUDT 从 `A` 永久转移至 `B`，无强关 | xUDT 资产通道仍在 90 笔处剪枝；或 UDT 高在途释放后余额与槽位不守恒 | P1 |
| `PCR-23` | - [x] `A - B` 两条 `300 CKB` 并行公开通道 `ch1`、`ch2`：先分别定向锁定 95 笔 `1 CKB` 持单（双通道均超旧 90 笔截断，每条剩余可用约 `205 CKB`、剩余 30 槽）；`B` 建单笔 `250 CKB`（严格大于任一单通道剩余流动性）的 `allow_mpp=true` 普通发票，`A` 发起自动路由 MPP 付款（预计 1–2 分钟，上限 5 分钟） | `250 CKB` MPP 付款在 `60s` 内 `Success`（原像匹配）、`B` 发票 `Paid`；`ch1` 与 `ch2` 双端均发生严格大于 `0` 的永久余额转移，双端观测各自一致且两通道转移额之和严格等于 `250 CKB`；原有 `95 + 95 = 190` 笔持单在双端仍全部 `Committed`、`Inflight`/`Received`，双通道保持 `ChannelReady` 且无强关 | 双并行通道均超 90 笔但未满槽时，多路径构建仍因在途衰减剪枝导致跨通道 MPP 失败或损坏既有持单 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 在途 TLC 计数衰减与路径剪枝（扩展协议与资产切片）
  - 扩展路由与资产入口突破旧 30/90 笔截断至 125 笔并验证满槽安全拒绝与释放补发
    - Trampoline 跳板路由（`A --public--> B(trampoline) --private--> C`）125 笔 + 第 126 笔 + 释放补发：PCR-19 [primary] -> SPEC-01
    - 私有末跳 `hop_hints`（`A --public--> B --private--> C`）125 笔 + 第 126 笔 + 释放补发：PCR-20 [primary] -> SPEC-01
    - `allow_self_payment` 三节点公开环路（`A -> B -> C -> A`）125 笔 + 第 126 笔 + 释放补发：PCR-21 [primary] -> SPEC-01
    - xUDT 资产单通道 125 笔 + 第 126 笔 + 释放补发：PCR-22 [primary] -> SPEC-01
  - 高在途非满槽多路径分片付款
    - 并行双通道均 95 笔在途（> 90 且未满槽）下 `250 CKB` 强制跨通道 MPP 分片成功：PCR-23 [primary] -> SPEC-02
  - 核心直连/多跳/并行/负向回归与不可黑盒内部边界（分流处置）
    - 直连、两跳、三跳菱形、并行对称分流、费用权衡、并发突发、协作/强关链上结算、双向 250、非对称 100 vs 125、重启与满槽 MPP：[not_applicable] — 已有覆盖：已由 [nervosnetwork/fiber-py-integration-test#171](https://github.com/nervosnetwork/fiber-py-integration-test/pull/171)（`PCR-01`–`PCR-18`）覆盖，避免重复建设。
    - 指数 500 封顶（`499`/`500`/`501`/`1000`）、精确内部概率阈值（`0.009999`/`0.01`）、`u128::MAX` 距离溢出、`usize::MAX` 计数溢出、双向聚合计数内部公式与 `wasm32` 目标：[not_applicable] — 不符合用例偏好（纯内部实现，不需暴露给用户）；按 [nervosnetwork/fiber-py-integration-test#172](https://github.com/nervosnetwork/fiber-py-integration-test/pull/172) 核查，上游 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 合入态（commit `95f7a802`）已在 `crates/fiber-lib/src/fiber/tests/graph.rs` 中全部覆盖（7 项 native + `wasm32` 单测）并通过 CI（对应 SPEC-03）。
    - 满 125 槽第 126 笔显式区分 `TlcNumberExceedLimit` 且不污染历史记忆：[not_applicable] — 面向用户的既有可观测能力缺口已独立跟踪于 [nervosnetwork/fiber#1891](https://github.com/nervosnetwork/fiber/issues/1891) / [nervosnetwork/fiber#1904](https://github.com/nervosnetwork/fiber/pull/1904) 与 [nervosnetwork/fiber-py-integration-test#174](https://github.com/nervosnetwork/fiber-py-integration-test/pull/174)。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：扩展路由与资产入口在高在途计数下不再被提前剪枝且保持满槽与释槽守恒
- Condition: 通道满足容量、流动性、启用状态、到期时间与手续费上限约束，纯历史概率 `>= 0.01`，通过 Trampoline 转发、私有末跳 `hop_hints`、`allow_self_payment` 环路或 xUDT 通道发起超过旧阈值（30/90 笔）直至通道默认上限 125 笔的并发持单付款；随后发起第 126 笔并执行结算与取消释放再补发。
- Expected: 上述入口均经 `find_path` → `eval_and_update`，不再因在途计数衰减提前剔除可用路径，均可锁定 125 笔并发持单；第 126 笔在有限时间内失败且不损既有 125 笔、不触发强关；结算/取消释放后对应槽位与在途计数正确扣减并可补发恢复至 125 笔，各参与方本金与转发费精确守恒。
- Observable: 全部参与方 `get_payment`、`get_invoice`、`list_channels` 中的活跃 `Committed` TLC 集合、通道状态与 CKB/xUDT 余额变化。
- Basis: [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886)、[nervosnetwork/fiber#1875](https://github.com/nervosnetwork/fiber/issues/1875)、`crates/fiber-lib/src/fiber/graph.rs`（`eval_and_update`、`find_trampoline_route`、`inner_find_path`、`adjust_target_for_route_self`）。
- Source: explicit
- Testing: required

### SPEC-02：高在途非满槽并行通道仍支持跨通道 MPP 分片付款
- Condition: `A - B` 间存在两条并行公开通道，每条通道均已锁定超过旧 90 笔阈值（95 笔）的持单但仍保留空槽与部分可用余额；发起一笔总额大于任一单通道剩余流动性但小于双通道剩余流动性之和的 `allow_mpp=true` 付款。
- Expected: `build_payment_routes` 与 `binary_find_path_in_range` 调 `find_path` 时不再因 `pending_count >= 90` 剪枝候选通道，成功拆分多分片经双通道完成支付，且不损坏既有在途持单。
- Observable: `get_payment` 为 `Success`（原像匹配）、收款方 `get_invoice` 为 `Paid`、双通道双端余额转移均大于 `0` 且合计严格等于付款金额、原有 190 笔持单仍全部 `Committed`。
- Basis: [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886)、`crates/fiber-lib/src/fiber/payment.rs`（`build_payment_routes`）、`crates/fiber-lib/src/fiber/graph.rs`（`resolve_route`、`eval_and_update`）。
- Source: explicit
- Testing: required

### SPEC-03：纯内部数值与概率边界由上游 Rust 双目标单测覆盖
- Condition: `eval_and_update` 面临 `0.009999`/`0.01` 概率边界、指数 500 封顶（`499`/`500`/`501`/`1000`）、`u128::MAX` 距离溢出、`usize::MAX` 计数溢出与双向计数聚合。
- Expected: `< 0.01` 剪枝、`>= 0.01` 保留并保持 `NodeHeapElement.probability` 不衰减、指数封顶 500 避免溢出与符号回绕、溢出边安全跳过且在 native 与 `wasm32` 下行为一致。
- Observable: 上游 `crates/fiber-lib/src/fiber/tests/graph.rs` 7 项双目标单测结果。
- Basis: [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886)（commit `95f7a802` / `d9512640`）。
- Source: explicit
- Testing: not_tested — 不符合本仓库黑盒用例偏好（纯内部实现，已核查上游 Rust 单测完整覆盖，见测试树分流说明）。

## 验证设计

- **独立预期**：
  - 125 笔并发上限独立来源于通道协议常量 `MAX_TLC_NUMBER_IN_FLIGHT = 125` 与 [nervosnetwork/fiber#1875](https://github.com/nervosnetwork/fiber/issues/1875)。
  - 余额与手续费守恒由发款前全参与方通道快照 `L0`/`R0` 与笔数、金额、原像及反向逐跳费率公式 `(amount * rate + 999_999) // 1_000_000` 独立推导（`PCR-19` 跳板费固定为 `0.005 CKB`；`PCR-21` 三节点环路 `C->A = 1 CKB`、`B->C = 1 CKB + fee_c`、`A->B = B->C + fee_b`）。
  - `PCR-23` 通过使 `250 CKB > 单通道可用 ~205 CKB` 在数学上强制必须同时跨越两条均已超 90 笔的并行通道分片，并独立核对双端两条通道转移额均大于 `0` 且之和精确等于 `250 CKB`。
- **实际入口与观察**：全部 5 条用例均经未修改 `release` `fnn` 节点的公开 JSON-RPC（`open_channel`、`list_channels`、`graph_channels`、`graph_nodes`、`new_invoice`、`get_invoice`、`settle_invoice`、`cancel_invoice`、`send_payment`、`build_router`、`send_payment_with_router`、`get_payment`）驱动，使用 `try_count = 1`，全量执行多视角通道状态、活跃 `Committed` TLC 集合与余额守恒断言，不依赖 debug-only `get_payment.routers`。
- **证明边界**：本批用例属于真实节点黑盒 JSON-RPC 集成层，证明 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 对 Trampoline、私有 `hop_hints`、`allow_self_payment` 环路、xUDT 与高在途跨通道 MPP 的端到端修复效果及账本/槽位守恒；核心直连/多跳/并发/关通道由 [nervosnetwork/fiber-py-integration-test#171](https://github.com/nervosnetwork/fiber-py-integration-test/pull/171) 证明，纯内部数值边界由 [nervosnetwork/fiber#1886](https://github.com/nervosnetwork/fiber/pull/1886) 上游 Rust 单测证明。
