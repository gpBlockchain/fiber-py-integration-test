# TLC 在途槽位上限错误（`TlcNumberExceedLimit`）用例

## 导读

- **这个改动要做什么**：把通道在途 TLC 数量达到上限的失败从通用流动性不足错误中拆出来，避免单次槽位满把健康通道永久标成余额不足、阻断释放槽位后的后续支付。
- **行为变化**：
  - 改动前（`merge-base` `1705ddcb`）：直连、转发或 MPP 支付撞到在途 TLC 数量上限时，通道返回通用临时通道错误并把该金额写入路由失败历史；不仅当笔支付最终被掩盖成无可用路径或 MPP 路由不足，释放槽位后即使发更大金额（甚至重启节点）仍持续报无可用路径，直到历史衰减。
  - 改动后（PR #1904 `3e0fa66f`）：通道返回专用槽位上限错误，付款端停止本笔重试且不写入路由余额失败历史，释放槽位后无需重启即可立即成功支付更大金额。该改动引入新协议错误码并推进数据库版本至 `20261221000001`，作用于 `v0.11.0-rc3` 及之后的节点，旧版节点无法向前打开已升级数据库，且在混版本多跳中无法解码新错误码。
- **最怕出什么问题**：
  - 槽位满仍污染路由历史，释放槽位后仍报无路径；或反过来误把金额/在途总额超限当槽位满而丢失流动性回退。
  - 直连与转发对外部调用方展示的失败文本不一致（直连报英文句式、转发报错误码名），导致调用方或既有回归用例断言失效。
  - 存在空闲备选路径或并行通道时，因新逻辑一律不重试而比改动前出现退化（原本可自动改道成功，改动后连笔失败）。
  - 多片 MPP 中一片已到达收款端在途、另一片撞槽位上限时，整笔支付既不重试也不落失败原因，长期挂起直到超时丢弃真实错误。
  - 混版本网络中旧节点收到新错误码变成无效洋葱错误，升级/降级损坏既有支付记录或通道。
- **能测到什么**：在真实 CKB `0.210.0` devnet 与 `release` 构型 `fnn` 上，经公开 JSON-RPC 与节点启停/升级操作，可黑盒验证直连（小上限、默认 125 上限、0 上限及不对称双向独立）、多跳（中继自占与付款方占满，含重启对照）、单通道与多片 MPP、备选路径与并行通道、流动性/在途总额对照、并发释放交错与关闭余额守恒、既有路由历史保留，以及 `V0101_DEV -> CURRENT_DEV` 升级/重启持久化/降级拒绝。
- **测不到的**：
  - 面向外部可观测性不足（后续可视需要向上游 `nervosnetwork/fiber` 反馈）：`get_payment` RPC 仅暴露自由文本 `failed_error` 而不暴露结构化 `failed_error_code`（导致直连与转发文本不一致）；`release` 构型不暴露内部 `PaymentHistory` 精确 `fail_amount`/`success_amount` 与 `get_payment.routers`，通过释放后更大金额支付与通道余额变化间接证明。
  - 纯内部实现（已核查上游 Rust 单测覆盖并标记缺口）：新错误码线协议编解码与 bincode 变体索引（已由 `fiber-types` 2 条单测覆盖）、三类跳位分支（含诚实节点正常不触发的末跳防御分支，已由 `fiber-lib::history` 1 条单测覆盖）、底层 `AddTlc` 入站/出站计数检查（已由 `fiber-lib::channel` 3 条单测覆盖）；上游单测缺口（LSP 托管延迟重试闭环、commit 宣称的并行通道回归、`failed_error` 断言、多片 MPP 部分撞槽位与既有历史保留）已记录留待后续跟进。
  - 混版本线协议互操作（`TLCLIM-12`）：已在 Phase 1 使用固定 `merge-base` (`1705ddcb`) 与 PR #1904 (`3e0fa66f`) 实测验证，但仓库内置 `FiberConfigPath` 暂无 `v0.11.0-rc3` 前置对照二进制，按零环境变量要求暂不自动化、保留 `- [ ]`。

依据：[Fiber PR #1904](https://github.com/nervosnetwork/fiber/pull/1904)（fix `#1891`），固定 `merge-base` `1705ddcb84e015b353c2271bcbe4bd5b988c4061`、PR head `3e0fa66f504be3897391afc2ae4eef4a0e823075`；源码核对 `crates/fiber-types/src/payment.rs`、`crates/fiber-types/src/onion.rs`、`crates/fiber-lib/src/fiber/{channel,history,payment,graph,network}.rs`、`crates/fiber-lib/src/lsp/{mod,service}.rs`、`crates/fiber-store/src/migrations/mig_20261221_tlc_error_code.rs`。

## 需要你决定

无（owner 已确认暂不在上游 PR #1904 评论，先按 PR #1904 `3e0fa66f` 当前实现沉淀长期黑盒回归用例并修复既有 `test_max_tlc_number_in_flight.py`；直连/转发文案差异、备选路径无同笔改道、多片 MPP 部分撞槽位挂起及混版本 `InvalidOnionError` 四项上游观察均保留记录，待后续统一跟进）。

## 用例

公共约定：
- **环境与构建**：使用 CKB `0.210.0` devnet 与 `release` 构型 `fnn`（零额外环境变量，使用内置 `FiberConfigPath.CURRENT_DEV` 与 `FiberConfigPath.V0101_DEV`）；每条用例在独立 `FiberTest` / `MigrationFiberTest` 中执行，避免 `PaymentHistory` 与通道拓扑串扰。
- **槽位占满构造**：节点关闭自动接单（`auto_accept_channel_ckb_funding_amount: 0`），开通道时经 `open_channel` / `accept_channel` 显式配置 `max_tlc_number_in_flight`，通过接收端 hold invoice 发送在途支付并等待双端确认到达 `Received` / `Inflight` 且目标通道活跃 TLC 数等于上限。
- **双端与资金核对**：所有涉及通道与资金的用例均独立查询链路所有相关节点的 `list_channels(include_closed=true)` 与 `list_channels(only_pending=true)`，核对通道保持 `ChannelReady`、失败支付不扣减余额、无非预期活跃 TLC；结算与关闭后按本金与中继转发费 `(amount * rate + 999_999) // 1_000_000` 精确核对双端余额守恒。
- **等待窗口**：单次支付/持单确认等待上限 `60s`，通道就绪上限 `120s`；默认 125 槽位场景总耗时约 2–3 分钟，其余单条用例约 1–2 分钟。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `TLCLIM-01` | - [x] 在直连公开通道 `A -> B`（`B` 设定 `max_tlc_number_in_flight = 2`）上用 2 笔 `1 CKB` hold invoice 占满槽位后，`A` 发送第 3 笔 `1 CKB` 普通发票支付；确认失败后 `B` 结算其中 1 笔持单释放槽位，`A` 不重启直接发送 `2 CKB` 普通发票支付（预计 1 分钟） | 第 3 笔 `1 CKB` 支付进入 `Failed`，`failed_error` 明确指向槽位上限（`"The tlc number exceed limit of this channel"` 或 `"TlcNumberExceedLimit"`，绝不报 `no path found`）；`A`、`B` 双端通道保持 `ChannelReady`、活跃 TLC 仅含 2 笔持单且无非预期扣款、目标发票仍 `Open`；释放 1 笔持单后 `2 CKB` 支付立即 `Success`，双端余额按 `1 + 2 = 3 CKB` 结算并保留 1 笔持单在途 | 直连槽位满仍报 `no path found` 或污染余额历史导致释放后大额支付失败 | P0 |
| `TLCLIM-02` | - [x] 在三节点 `A -> B -> C`（`B -> C` 设定 `C` 侧 `max_tlc_number_in_flight = 2`、费率 `1000`）中，分别验证（a）`B` 自发 2 笔直连持单占满 `B -> C` 与（b）`A` 经 `B` 发 2 笔持单占满 `B -> C`；随后 `A` 发 `1 CKB` 支付给 `C`，失败后释放 1 笔持单，`A` 不重启及重启后各发 1 笔 `2 CKB` 支付给 `C`（预计 2 分钟） | 两种占满方式下 `A` 的 `1 CKB` 支付均进入 `Failed` 且 `failed_error` 为 `TlcNumberExceedLimit`（非 `no path found`）；`A`/`B`/`C` 四视角通道保持 `ChannelReady`、无余额扣减；释放 1 笔持单后 `A` 不重启与重启后发送的 `2 CKB` 支付均 `Success`，`A-B`、`B-C` 余额按本金与 `B` 转发费精确更新 | 多跳转发撞满槽仍把远端通道记入持久失败历史，导致不重启或重启后均无法恢复 | P0 |
| `TLCLIM-03` | - [x] 在直连通道 `A -> B` 使用系统默认上限（`max_tlc_number_in_flight = 125`）占满全部 125 笔 `1 CKB` 持单后发送第 126 笔 `1 CKB` 支付；释放 1 笔持单后不重启发送 `2 CKB` 支付（预计 2–3 分钟） | 前 125 笔全部进入在途（不被路由待决衰减提前拦截）；第 126 笔进入 `Failed` 且报错明确指向槽位上限而非 `no path found`；释放 1 笔后 `2 CKB` 立即 `Success`，双端余额与 124 笔在途计数守恒 | 默认 125 满槽路径与小上限表现不一致、触发路由衰减误判或高槽位下状态异常 | P1 |
| `TLCLIM-04` | - [x] 在直连通道 `A -> B`（`A` 设定入站上限 `0`、`B` 设定 `3`）上验证 `B -> A` 发款失败与 `A -> B` 发款成功，并在不对称上限通道 `A <-> C`（`A` 入站上限 `1`、`C` 入站上限 `3`）上占满 `C -> A` 的 1 个槽位后验证 `C -> A` 第 2 笔失败而 `A -> C` 仍可并发完成 3 笔在途持单且第 4 笔失败（预计 1.5 分钟） | `max_tlc_number_in_flight = 0` 方向拒绝且报错指向槽位上限，反向不受影响；不对称通道中两个方向的槽位上限严格独立，一侧撞满槽不阻塞也不污染反向支付，双端通道与余额状态一致 | `0` 上限边界行为异常或双向 TLC 槽位计数相互串扰 | P1 |
| `TLCLIM-05` | - [x] 在直连通道 `A -> B`（`B` 设定 `max_tlc_number_in_flight = 2`）占满 2 笔持单后，`A` 向 `B` 的 `allow_mpp=true` 发票（`10 CKB`、`max_parts=3`）发起付款；失败后释放 1 笔持单，不重启连续发送 `10 CKB` 与 `20 CKB` MPP 支付（预计 1 分钟） | 满槽时 `10 CKB` MPP 仅执行 1 次失败尝试即进入 `Failed`（日志失败增量等于 1，不触发多轮二分重试，报错指向槽位上限而非 `Failed to build enough routes for MPP payment`）；释放 1 笔持单后 `10 CKB` 与 `20 CKB` 均 `Success`，双端通道与余额按 `1 + 10 + 20 = 31 CKB` 守恒 | MPP 在满槽通道触发多轮二分重试把失败金额打低到极小值，导致释放后仍报 MPP 路由不足 | P0 |
| `TLCLIM-06` | - [x] 负向对照（流动性/在途总额超限不被误判为槽位满）：在四节点菱形 `A-B-C`（低费率 100）+ `A-D-C`（高费率 1000）中，分别构造（a）`A -> B -> C` `60 CKB` 超过 `B -> C` `50 CKB` 余额（`TlcAmountExceedLimit`）与（b）`C -> B -> A` `30 CKB` 超过 `B -> A` `20 CKB` `max_tlc_value_in_flight`（`TlcValueInflightExceedLimit`）；均由发起方自动路由付款（预计 2 分钟） | 两种场景下中继 `B` 均仍映射为 `TemporaryChannelFailure`，发起端自动改道经 `D` 完成付款并使 `D-C` / `D-A` 余额精确扣减，`B-C` / `B-A` 余额与通道状态不变 | 错误把余额不足或 `max_tlc_value_in_flight` 也映射到 `TlcNumberExceedLimit`，破坏正常的流动性重试与改道 | P0 |
| `TLCLIM-07` | - [x] 多片 MPP 部分撞槽位上限：在直连双通道 `A - B`（`ch1` 100 CKB 空闲、上限 10；`ch2` 100 CKB 上限 2 且已显式占满 2 笔 `1 CKB` 持单）向 `B` 的 `150 CKB` MPP 发票（`max_parts=3`）发款；确认 Part 1 落地 `ch1` 且 Part 2 在 `ch2` 撞 `TlcNumberExceedLimit` 后记录观测状态，由 `B` 取消该发票并释放 `ch2` 1 个槽位后重发 `150 CKB` MPP 支付（预计 1.5 分钟） | Part 1 落地 `ch1` 在途、Part 2 在 `ch2` 命中 `TlcNumberExceedLimit` 期间双通道保持 `ChannelReady` 且 `ch2` 原有 2 笔持单不受影响（记录 `[OBS TLCLIM-07]`）；取消发票后 Part 1 全额退回 `A`、`ch1` 在途清零；释放 `ch2` 1 个槽位后新 `150 CKB` MPP 支付 `Success`，双端净结算 `151 CKB` 精确守恒 | 多片 MPP 部分撞槽位导致通道异常、原持单损坏或分片资金无法回收 | P1 |
| `TLCLIM-08` | - [x] 备选路径/并行通道满槽行为：验证（a）直连双并行通道 `A - B`（`ch1` 600 CKB 上限 1 已满、`ch2` 200 CKB 上限 5 空闲）第 2 笔自动走 `ch2` 成功；（b）远端菱形 `A -> B -> C`（低费率 100、`B -> C` 上限 2 被 `B` 自发持单占满）+ `A -> D -> C`（高费率 1000 空闲）中 `A` 连续发起两笔 `1 CKB` 付款，释放 `B -> C` 1 个槽位后再发 `2 CKB`（预计 2 分钟） | 直连双并行通道第 2 笔经空闲 `ch2` 成功；远端菱形按 PR #1904 当前实现（不自动重试），前两笔均干净 `Failed` 且 `failed_error` 为 `TlcNumberExceedLimit`、`D-C` 余额不变且各通道 `ChannelReady`（记录 `[OBS TLCLIM-08]`），释放 `B -> C` 1 个槽位后第 3 笔 `2 CKB` 立即经低费率 `A -> B -> C` 成功 | 满槽并行/备选拓扑下通道状态异常、错误误报或释放后无法回到低费率主路径 | P1 |
| `TLCLIM-09` | - [x] 既有路由历史保留：在 `A -> B -> C`（`B -> C` 上限 2、可用余额 `50 CKB`、低费率 100）+ `A -> D -> C`（可用余额 `500 CKB`、高费率 1000）中，先让 `A` 发送 `80 CKB` 在 `B -> C` 触发真实余额不足（记住流动性失败并经 `D -> C` 成功），再由 `B` 占满 `B -> C` 槽位并让 `A` 显式路由探测 `B -> C` 触发 `TlcNumberExceedLimit`，释放 `B -> C` 槽位后由 `A` 分别自动路由发 `80 CKB` 与 `10 CKB`（预计 2 分钟） | `TlcNumberExceedLimit` 不覆盖也不清除 `B -> C` 已有的 `80 CKB` 流动性失败记录：释放槽位后 `80 CKB` 仍避开 `B -> C`（`B` 不再新增余额不足日志）经 `A -> D -> C` 成功，而 `10 CKB` 经低费率 `A -> B -> C` 成功；三端余额与费率核对精确 | 处理槽位上限错误时意外清空或篡改通道既有 `PaymentHistory` | P2 |
| `TLCLIM-10` | - [x] 并发与生命周期交错：在 `A -> B -> C`（`B -> C` 上限 2、费率 1000）满槽期间并发发起 2 笔 `1 CKB` 支付，随后交错结算 `hold_0` 与取消 `hold_1` 并并发发起 2 笔 `2 CKB` 支付；在途归零后校验四视角余额守恒并协作关闭 `B -> C` 通道（预计 2 分钟） | 满槽期间并发被拒支付均报 `TlcNumberExceedLimit` 且零扣款；交错结算 `hold_0` 成功、取消 `hold_1` 失败退回，两笔并发 `2 CKB` 支付均 `Success`，四视角活跃 TLC 归零、余额按 `5 CKB` 本金及精确中继费守恒；协作关闭 `B -> C` 后双端均达 `Closed` 且共享同一关闭交易哈希 | 满槽竞争与槽位释放交错引发通道状态机卡死、TLC 计数泄漏或关闭资金不守恒 | P1 |
| `TLCLIM-11` | - [x] 存储升级、持久化与降级拒绝：在内置 `V0101_DEV` 双节点上建上限 2 的公开 V2 通道并产生 1 笔旧满槽失败记录 -> 停机备份并经 `CURRENT_DEV` 预检与原地迁移至 `20261221000001` -> 验证旧记录与通道完整 -> 产生 1 笔新槽位失败记录并重启 `CURRENT_DEV`（确认无二次迁移且记录持久化、释放槽位后 `2 CKB` 成功）-> 停机后尝试用 `V0101_DEV` 打开已升级目录并用 `CURRENT_DEV` 复开确认数据完好（预计 2 分钟） | 升级迁移日志包含 `20261221000001` 与 `Migration complete`，升级前后旧失败记录与通道状态一致；重启后无二次迁移提示、新槽位失败记录完整可读且 `2 CKB` 支付成功、余额守恒；旧版 `V0101_DEV` 打开升级目录以非零退出码拒绝启动，且 `CURRENT_DEV` 复开同一目录后原记录与通道均完好 | 枚举追加破坏既有 bincode 记录反序列化、新变体重启丢失，或旧版二进制静默损坏新版数据库 | P0 |
| `TLCLIM-12` | - [ ] 混版本线协议互操作（Phase 1 已以固定 `merge-base` 与 PR #1904 实测验证；内置 `FiberConfigPath` 暂无 `v0.11.0-rc3` 前置版本故暂不自动化）：构造（a）`A(merge-base) -> B(PR #1904) -> C(PR #1904)` 与（b）`A(PR #1904) -> B(merge-base) -> C(merge-base)`，在 `B -> C` 满槽时发 `1 CKB`，释放 1 个槽位后再发 `2 CKB`（预计 2 分钟） | （a）旧节点 `A` 收到 `UPDATE \| 27`（`0x101B`）无法解码回退 `InvalidOnionError` 且不改道，但 `A-B` 通道保持 `ChannelReady`（不 panic、不强关），释放槽位后 `2 CKB` 经 `A -> B -> C` 恢复成功；（b）旧中继 `B` 返回旧 `TemporaryChannelFailure`，新节点 `A` 自动改道成功且双端通道安全 | 混版本网络中未知错误码触发旧节点 panic、通道强关或路由永久锁死 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 在途 TLC 数量达到上限时的错误区分与路由历史保护
  - 正向：不污染路由历史，释放槽位后大额支付无需重启恢复
    - 直连单通道（小上限 2）：TLCLIM-01 [primary] -> SPEC-01, SPEC-02
    - 多跳转发（中继自占与付款方占满，含重启对照）：TLCLIM-02 [primary] -> SPEC-01, SPEC-02
    - MPP 单满槽通道（单次尝试不二分污染）：TLCLIM-05 [primary] -> SPEC-01, SPEC-03
  - 边界：上限值、方向与既有状态
    - 系统默认最大上限 125 满槽与释放恢复：TLCLIM-03 [primary] -> SPEC-01, SPEC-02
    - 上限为 0 与双向不对称上限独立计数：TLCLIM-04 [primary] -> SPEC-01, SPEC-02
    - 既有 `PaymentHistory` 流动性失败记录不被覆盖或清除：TLCLIM-09 [primary] -> SPEC-02
  - 负向：非槽位上限错误仍维持原有流动性语义
    - 余额不足与 `max_tlc_value_in_flight` 超限仍走 `TemporaryChannelFailure` 改道：TLCLIM-06 [primary] -> SPEC-04
  - 复杂拓扑与多片 MPP 边界
    - 多片 MPP 部分分片在途 + 另一分片撞槽位上限：TLCLIM-07 [primary] -> SPEC-03
    - 远端备选路径与直连并行通道满槽时的选路/改道行为：TLCLIM-08 [primary] -> SPEC-02
  - 并发与生命周期交错
    - 满槽并发发款、交错结算/取消持单及协作关闭余额守恒：TLCLIM-10 [primary] -> SPEC-01, SPEC-02
  - 存储升级、持久化与兼容性
    - `V0101_DEV -> CURRENT_DEV`（`20261221000001`）迁移、重启持久化及降级拒绝：TLCLIM-11 [primary] -> SPEC-05
    - 新旧版本混跑多跳互操作（Phase 1 实测完成，待内置 `v0.11.0` 历史版本后自动化）：TLCLIM-12 [primary] -> SPEC-06
  - 集成测试边界外项
    - [not_applicable] — 不符合用例偏好：`get_payment` RPC 未暴露结构化 `failed_error_code`，`release` 构型不暴露内部 `PaymentHistory` pair map 与 `routers`（历史无污染通过释放后大额支付黑盒证明）。
    - [not_applicable] — 不符合用例偏好：`TlcErrorCode::TlcNumberExceedLimit` 线协议 u16 编码（`UPDATE | 27`）与 bincode 索引 `25` 属纯内部编码契约，已由 `crates/fiber-types/src/payment/tests.rs` 2 条单测覆盖。
    - [not_applicable] — 不符合用例偏好：`history.rs` 末跳 `index == len - 1` 分支在诚实双端协议下不会被正常触发（出站方本地先拦截），属防御性内部逻辑，已由 `crates/fiber-lib/src/fiber/tests/history.rs::test_tlc_slot_limit_does_not_record_liquidity_failure` 覆盖。
    - [not_applicable] — 不符合用例偏好：LSP 托管支付 `is_permanent_hosted_payment_failure(TlcNumberExceedLimit) == false` 分类逻辑已在 `crates/fiber-lib/src/lsp/tests/mod.rs` 单测覆盖（上游完整托管延迟重试闭环测试缺口已记录待跟进）。
    - [not_applicable] — 不符合用例偏好：恶意对端无视约定超发入站 `AddTlc` 需经 `p2p-tap` 构造违规消息，超出本轮常规付款回归范围；底层入站计数检查已由 `crates/fiber-lib/src/fiber/tests/channel.rs` 与 `channel/tests.rs` 覆盖。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：槽位上限错误与通用流动性错误区分并明确暴露

- Condition: 直连或转发通道上活跃出站 TLC 数量已达到对端声明的 `max_tlc_number_in_flight`（或系统上限 125），继续向该通道发起或转发新支付。
- Expected: 通道产生专用 `TlcNumberExceedLimit` 错误而非 `TemporaryChannelFailure`；当笔支付停止重试并终态为 `Failed`，向调用方暴露可识别的槽位上限原因（直连首跳为 `"The tlc number exceed limit of this channel"` 或 `"TlcNumberExceedLimit"`，转发为 `"TlcNumberExceedLimit"`，绝不掩盖为 `no path found`），通道双端保持 `ChannelReady` 且无资金扣减。
- Observable: `get_payment` 返回的 `status` 与 `failed_error`，以及链路两端 `list_channels(include_closed=true)` 状态、活跃 TLC 与余额。
- Basis: [Fiber Issue #1891](https://github.com/nervosnetwork/fiber/issues/1891)、[PR #1904](https://github.com/nervosnetwork/fiber/pull/1904) 与 owner 确认按当前实现沉淀长期回归。
- Source: explicit
- Testing: required

### SPEC-02：槽位上限错误不污染通道余额历史

- Condition: 支付在直连或转发路径上因 `TlcNumberExceedLimit` 失败后，原占槽持单至少释放 1 个槽位。
- Expected: 付款端未对该通道写入余额失败上界，也不覆写或清除既有真实流动性失败记录；释放槽位后无需重启节点即可通过同一通道成功完成更大金额支付；当前实现下远端满槽不自动在当笔内改道至高费率备选路径，但释放后立即恢复经低费率主路径成功。
- Observable: 释放槽位后不重启与重启后的更大金额 `send_payment` 结果、路由实际消耗的通道余额与手续费。
- Basis: [PR #1904](https://github.com/nervosnetwork/fiber/pull/1904) 正文、`history.rs:301/345/443` 及 Phase 1 对照实测。
- Source: explicit
- Testing: required

### SPEC-03：MPP 遇槽位上限不触发二分历史污染且多片部分失败须安全收口

- Condition: `allow_mpp = true` 的支付在单满槽通道发起，或在多通道拆片后部分分片落地在途而另一分片撞 `TlcNumberExceedLimit`。
- Expected: 单满槽通道仅执行 1 次尝试即停止，不触发多轮二分拆片污染历史，释放槽位后同等及更大金额 MPP 支付成功；多片部分撞槽位时双通道保持安全、既有持单不受损，取消发票可完整退回在途分片并在释放槽位后成功完成同等金额 MPP 支付。
- Observable: `get_payment` 状态演变与 `failed_error`、节点日志失败尝试计数、双端活跃 TLC 与最终余额守恒。
- Basis: [PR #1904](https://github.com/nervosnetwork/fiber/pull/1904) `payment.rs` 单测、Phase 1 实测观察与 owner 确认。
- Source: explicit
- Testing: required

### SPEC-04：真实余额不足与在途总额超限保持 `TemporaryChannelFailure` 语义

- Condition: 通道在途 TLC 数量未达上限，但出站余额不足（`TlcAmountExceedLimit`）或超过 `max_tlc_value_in_flight`（`TlcValueInflightExceedLimit`）。
- Expected: 仍映射为 `TemporaryChannelFailure`，付款端记录余额失败上界并自动重试改道至可用备选路径。
- Observable: 存在空闲备选路径时首笔付款自动改道成功、中继映射日志及备选路径通道余额变化。
- Basis: `crates/fiber-lib/src/fiber/channel.rs:1284-1288` 显式保留的映射边界。
- Source: explicit
- Testing: required

### SPEC-05：存储版本推进兼容旧数据升级、持久保存新变体并阻止旧版降级

- Condition: 节点从 `V0101_DEV`（含既有失败支付）升级至 `CURRENT_DEV`（`20261221000001`），产生 `TlcNumberExceedLimit` 失败记录后重启，再用旧版二进制打开同一目录。
- Expected: 迁移平滑通过且旧支付与通道保持可用；重启后无二次迁移提示、新失败记录可读且后续支付正常；旧版二进制以明确版本过高错误拒绝启动而不破坏库文件。
- Observable: 预检与迁移日志、`get_payment` 升级/重启前后返回值、通道状态、旧二进制退出码与错误输出。
- Basis: `crates/fiber-store/src/migrations/mig_20261221_tlc_error_code.rs` 与 `crates/fiber-types/src/payment/tests.rs`。
- Source: explicit
- Testing: required

### SPEC-06：混版本网络中协议错误码演进不破坏通道安全

- Condition: `merge-base` 与 PR #1904 节点混组多跳网络并在 `B -> C` 满槽时发款。
- Expected: 任何版本组合下均不触发节点崩溃或通道强关，释放槽位后通道恢复可用；旧节点收到 `UPDATE | 27` 回退 `InvalidOnionError` 属当前线协议演进表现。
- Observable: 付款终态、`failed_error`、日志错误归因、链路各端通道状态及释放后的后续支付结果。
- Basis: `crates/fiber-types/src/payment.rs:442`、`crates/fiber-types/src/onion.rs:140`、`crates/fiber-lib/src/fiber/payment.rs:2518` 与 Phase 1 Probe 7 实测。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：每条用例均以发款前双端通道快照（余额、在途余额、活跃 TLC 列表）与通道费率配置作为独立基线；金额守恒与中继手续费按 `(amount * rate + 999_999) // 1_000_000` 独立手算；历史未污染不依赖读取内部 `PaymentHistory`，而是以"释放 1 个槽位后、不重启直接发送严格大于被拒金额（如 `2 CKB > 1 CKB`）的新支付成功"作为反事实外部判据（已在 `merge-base` 上证实相同步骤触发 `no path found` 红灯）。
- **实际入口与观察**：全部自动化用例运行在真实 CKB `0.210.0` devnet 与 `release` 构型 `fnn` 节点上，经公开 JSON-RPC 与真实启停/迁移 CLI 驱动，无需任何环境变量；每条用例同步查询链路所有相关节点的通道状态，不以发起端单边状态替代对端验证。自动化落在 `test_cases/fiber/devnet/send_payment/path/test_tlc_number_exceed_limit.py`（`TLCLIM-01`–`TLCLIM-10`）与 `test_cases/fiber/devnet/migration/test_tlc_number_exceed_limit_migration.py`（`TLCLIM-11`），并同步修复既有 `test_cases/fiber/devnet/open_channel/test_max_tlc_number_in_flight.py`。
- **证明边界**：本批用例证明黑盒真实节点在公开协议与运维边界下的可观察行为，不宣称读取 `release` 不可见的内部 `PaymentHistory` map、`last_error_code` 或 debug-only `routers`；`TLCLIM-12` 保留 `- [ ]` 待仓库引入 `v0.11.0` 历史 `FiberConfigPath` 后补齐自动化。
