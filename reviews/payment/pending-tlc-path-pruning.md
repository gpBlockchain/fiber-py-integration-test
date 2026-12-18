# 在途 TLC 计数衰减与路径剪枝用例

## 导读

- **这个改动要做什么**：让寻路阶段不再因为通道上同时挂起的在途付款（TLC）笔数过多而直接把唯一可用路径剔除掉。通道上的在途笔数仍然会提高该通道的选路成本，以便在有多条并行或备选路径时继续优先分流到更空闲的路径，但不会再在达到通道真实上限前提前报错找不到路。
- **行为变化**：
  - 改动前（影响 `v0.10.1`、`v0.11.0-rc2` 及本次改动基准提交之前的所有 `develop` 版本）：每多一笔在途付款，路径成功率都会乘以 `0.95`；在单条直连通道上达到 90 笔后，第 91 笔因低于 `0.01` 阈值而被提前剪枝并报无路可走，远低于默认允许的 125 笔并发上限。在多跳链路上，下游在途笔数还会在反向寻路中逐跳重复叠加，导致两跳单链路在 30 笔后（第 31 笔）即被提前剪枝，三跳单链路在 15 笔后即被剪枝。
  - 改动后（适用于包含本次改动的 `develop` 及后续合入版本，含原生与 WebAssembly 构建）：`0.01` 剪枝阈值仅基于历史成功概率判断；在途笔数衰减（指数上限封顶为 `500`）只作用于选路距离惩罚，且不再跨跳重复叠乘。直连与两跳单链路均可并发锁定至默认上限 125 笔；并行高负载通道在超过 90 笔后仍会优先选择更空闲的通道。
  - 需要注意的伴随行为：改动后默认 125 笔通道会真正触达第 126 笔满槽拒收。当前实现中，满槽错误会先以异步方式被通道层拒收、折叠为临时通道故障并写入该通道的历史失败金额，随后触发一次重路由并被无路可走错误覆盖；这既让调用方看不到具体的满槽原因，也会在短时间内（约 20.8 分钟衰减前）误拦截同一通道上更大金额的后续付款，即使已释放部分槽位。
- **最怕出什么问题**：单通道或两跳链路仍无法稳定达到 125 笔并发；结算或取消持单后槽位与在途计数未正确扣减，导致后续付款仍受阻或分流失效；并行高负载通道失去优先分流到空闲通道的能力；第 126 笔满槽后陷入无限重试、触发强关或损坏既有 125 笔持单；或高费用空闲路径在超出手续费上限时未回退到高在途低费路径。
- **能测到什么**：在本地 devnet 上使用未修改的真实发布版节点与公开 JSON-RPC 及运维操作（重启、断连重连），覆盖直连单通道 125 笔并发与结算/取消释放复发、两跳链路突破旧 30 笔阈值至 125 笔、第 126 笔满槽拒绝及历史记忆影响、并行直连通道高负载对称分流与双满 250 笔后第 251 笔拒绝、两跳下游被联合占满 125 笔时的中继转发失败、两跳费用与在途惩罚权衡及手续费上限回退、重启与断连重连清零内存态在途计数后的满槽改道、试算付款和显式构路入口在高在途下的行为，以及 4 节点 5 通道菱形拓扑下纯三跳 46 笔突破旧 15 笔阈值、双向共享跨链合并计数、双主路满槽自动故障切换、高负载交错结算/取消/补发、中继与发起端依次重启后的全量清仓 10 视角账本守恒。所有场景均分别独立核对各参与方通道状态、在途数量与余额守恒，不依赖仅调试构建才返回的路由字段。
- **测不到的**：
  - 在途惩罚指数 `500` 封顶、`499`/`500`/`501`/`1000` 精确边界、128 位无符号整数极限金额溢出与 64 位浮点数精度舍入：单通道真实上限为 125，无法在常规黑盒拓扑中稳定构造或隔离极值，应在 Fiber 上游 Rust 单元层验证。
  - 历史成功率精确阈值（`0.009999` 与 `0.01`）、低历史概率叠加高在途计数，以及 `NaN`/负数/零值概率注入：公开 JSON-RPC 无法直接注入精确内部概率值，应在 Fiber 上游 Rust 单元层验证。
  - 在途计数累加至整型上限的溢出分支与 32 位 WebAssembly 构建行为：超出常规黑盒集成测试能力，应在 Rust 单元层与 wasm 交叉测试中验证。
  - 多跳图算法内部距离数值、饱和平台期排序 tie-breaking 以及跨跳非重复叠乘的精确权重公式：公开接口不暴露内部距离与堆元素，应在 Rust 单元层验证。
  - 菱形或双向远端通道上同一通道两个方向合并计数的精确距离惩罚差值：改动后不再因合并计数而剪枝，仅影响内部距离权重差值，需在 Rust 单元层定量验证。
  - 通道层确认新挂起付款前并发发起多笔付款的极短内存竞态窗口：缺少公开同步屏障，黑盒无法稳定复现。
  - 超过 20.8 分钟的历史失败衰减恢复全过程：受编译期 30 分钟衰减常数约束，耗时过长，不纳入常规自动化回归。
  - 协商上限小于 125（如 10）的基础限额拒绝：已有既有集成测试覆盖，且本次改动未修改通道限额校验逻辑。
  - 性能基准测试：本阶段按需求明确排除。
  - 多路径分片满槽后的二分降额重探、跳板路由转发、私有路径提示及自付款环路在超过 90 笔在途下的组合行为：本批暂未展开，待后续确认是否单开切片。

依据：[Fiber PR #1886](https://github.com/nervosnetwork/fiber/pull/1886)（冻结 head `acfa5d9fd342c93660eb14ae22f2bb63808a3ac0`，merge_base `ee646fd588a24b95d504d45fbd40fb3311cdca42`，base `develop` tip `c859956fd207d9e2146d63c5ef1c959afce4acf6`）、[Issue #1875](https://github.com/nervosnetwork/fiber/issues/1875)；源码核查（`acfa5d9f`）：`crates/fiber-lib/src/fiber/graph.rs`（L48-52, L271-398, L585, L612-622, L667-717, L1090-1129, L1173-1245, L1279-1415, L1584-1600, L2192-2313, L2479-2963, L2971-3109）、`crates/fiber-lib/src/fiber/history.rs`（L16-22, L137-158, L281-385, L483-520, L591-642, L672-785）、`crates/fiber-lib/src/fiber/path.rs`（L39-74）、`crates/fiber-lib/src/fiber/channel.rs`（L385, L1247-1344, L3115-3139, L5803-5809, L7035-7112, L7220-7230, L7908-7922, L8720-8728, L9110-9175）、`crates/fiber-lib/src/fiber/payment.rs`（L51-52, L462-469, L1603-1825, L1976-1996, L2026-2057, L2169-2219, L2357-2554, L2660-2840）、`crates/fiber-lib/src/fiber/network.rs`（L155, L3911-3947, L5888-5965, L6202-6217, L6672-6691）、`crates/fiber-lib/src/rpc/channel.rs`（L701-715）、`crates/fiber-lib/src/rpc/payment.rs`（L224-248, L340-373）、`crates/fiber-lib/src/utils/arithmetic.rs`（L87-95）、`crates/fiber-lib/src/errors.rs`（L54-55）；测试仓库既有 [test_max_tlc_number_in_flight.py](../../test_cases/fiber/devnet/open_channel/test_max_tlc_number_in_flight.py)、[final-hop-route-history.md](final-hop-route-history.md) 与 [send-payment-unknown-hash.md](send-payment-unknown-hash.md)。自动化用例已全部映射至 [test_pending_tlc_path_pruning.py](../../test_cases/fiber/devnet/send_payment/path/test_pending_tlc_path_pruning.py)，仅面向 `release` 构型节点运行。

## 需要你决定

1. **`PCR-03`、`PCR-05`、`PCR-06`（`SPEC-05`，`Source: observation`）— 第 126 笔满槽终态错误被覆盖**：当通道达到 125 笔上限后，发送第 126 笔时 `send_payment` 会先异步返回 `Created`，通道层以 `TlcNumberExceedLimit` 拒收并映射为 `TemporaryChannelFailure` 后，20ms 重试因 `PaymentHistory` 剪枝失败，`get_payment.failed_error` 最终被覆盖为 `Build payment route error: Failed to build route, PathFind error: no path found`（`failed_error_code` 置空）。请决定：是否接受该现行错误文本作为 PR #1886 回归基线（仅断言终止为 `Failed` 且不死循环），还是要求上游像 Issue #1875 所提那样保留/透出具体满槽错误？
2. **`PCR-03`、`PCR-05`、`PCR-06`（`SPEC-05`，`Source: observation`）— 满槽拒收污染 `PaymentHistory`**：上述 `TemporaryChannelFailure` 会调用 `fail_pair_balanced` 写入 `fail_amount = amount`（并落盘）。由于 `cannot_send` 在约 20.8 分钟（`30 * ln(2)` 分钟）内不会放大 `fail_amount`，且结算/取消 `1 CKB` 持单仅将 `fail_amount` 抬升至 `1 CKB + 1`，同进程短时间内发送 `2 CKB` 付款仍会报 `no path found`（直连通道须重启/重连触发 `OwnedChannelUpdateEvent::Up` 才清理；两跳远端通道 `B-C` 即使重启发起方 `A` 也不会清理）。请决定：将其作为现行已知行为写入断言（允许失败并记录），还是按缺陷跟进并把 `2 CKB` 恢复预期定为成功？
3. **`PCR-08`（`SPEC-08`，`Source: observation`）— 重启/断连重连后内存态在途计数清零**：`GraphChannelStat` 仅存内存，节点重启或 `disconnect_peer`（触发 `OwnedChannelUpdateEvent::Down`）后，已锁定的 125 笔持单仍存在，但 `pending_count` 归零。若满槽通道 `ch1` 剩余流动性高于空闲通道 `ch2`，首轮尝试会先命中满槽 `ch1`（记录 `TlcNumberExceedLimit` 日志并污染 `ch1` 历史），再经 20ms 重试切到 `ch2` 成功。请决定：是否接受该行为作为现行限制？
4. **`PCR-07`（`SPEC-04`，`Source: observation`）— 在途惩罚与手续费权衡阈值**：在 `pending_count = 124` 时单跳距离惩罚增量约为 `1,097,173` shannon（`≈ 0.01097 CKB`），在 4 跳满载封顶 `500` 时达 `≈ 2.61e6 CKB`（受 `max_fee_amount` 与默认 `max_fee_rate = 5/1000` 约束）。请决定：多跳中在预算允许范围内为避开 124 笔通道多付 `0.003 CKB`（并在费差 `0.019 CKB > 0.01097 CKB` 时继续走繁忙低费通道）的现行公式行为是否作为 `PCR-07` 的确认预期？
5. **Phase 2 自动化落位与既有文件整合（不新增 Case ID）**：既有 [test_max_tlc_number_in_flight.py](../../test_cases/fiber/devnet/open_channel/test_max_tlc_number_in_flight.py) 中 `test_hold_invoice_occupies_tlc_number_in_flight_limit` 含旧注释说明 `0.95 ** pending_count < 0.01` 并以 `max_tlc_number_in_flight = 10` 规避 125 限制。请决定：Phase 2 是将直连 125/126 用例整合进该文件（同时更新注释）并将多跳/分流/重启/入口用例放到 `test_cases/fiber/devnet/send_payment/path/test_pending_tlc_path_pruning.py`，还是全部集中放入后者？
6. **环境与分支合入节奏（非用例预期）**：`origin/v0.11.0` 已在 PR #170 将 CKB 升级至 `0.210.0`（满足 PR #1842 要求 CKB `>= v0.209.0` 供 `get_live_cell` 返回 `block_hash`），当前仅剩余 Fiber 固定在 `v0.11.0-rc2`（不含 PR #1886）。在 `v0.11.0` 同步升级至包含 PR #1886 的 FNN 版本前，针对 `v0.11.0-rc2` 的 `send_payment/path` 运行时检查预计会在旧的第 91 笔直连 / 第 31 笔两跳截断处失败；待 `v0.11.0` 升级 FNN 后即可绿灯合并。
7. **未展开的协议切片（`[unanalysed]`）**：MPP 分片满槽二分降额重探、trampoline 转发、私有 `hop_hints` 末跳与 `allow_self_payment` 环路在 `> 90` 并发下的组合暂未纳入本批；请确认本轮保持排除，或指定需要追加的切片。

## 用例

公共约定：
- **环境与角色**：每条用例使用独立 `FiberTest`（避免 `PaymentHistory` 与内存态在途计数跨用例污染，且支持单跑与换序运行），运行未修改的真实发布版（release）`fnn` 与真实 CKB devnet（`CURRENT_DEV` 配置；注意基于 `develop` 的 PR #1886 构建在 Phase 2 需搭配 CKB `>= v0.209.0`）。除非另有说明，所有通道均为公开通道、使用默认 `max_tlc_number_in_flight = 125`、默认费率 `tlc_fee_proportional_millionths = 1000`（`0.1%`）、默认 `tlc_expiry_delta = 4h`，并已双端（三节点场景为三端四视角）确认 `ChannelReady` 且发起方 `graph_channels` 同步完成。
- **持单构造与精准填充**：持单发票通过收款方 `new_invoice`（仅传 `payment_hash`、不传 `payment_preimage`，`hash_algorithm = sha256`，金额默认为 `1 CKB = 100_000_000 shannon`）生成，原像由测试保存。并行通道需要精确控制某条通道的初始在途笔数时，使用 `build_router` 指定 `channel_outpoint` 后调用 `send_payment_with_router`（该入口同样经 `PaymentActor` 记入并释放 `GraphChannelStat`），待目标通道双端均达到预期 `Committed` 笔数后，再用自动路由 `send_payment` 执行探测；不要把手动路由付款本身当作自动选路证明。单通道批量锁定 125 笔时可连续提交后以 `0.2s` 间隔轮询双端 `list_channels`，避免逐笔 `sleep(1)`。
- **余额与 TLC 观察口径**：所有查询使用单次尝试客户端（`try_count = 1`，避免自动重试掩盖故障），且**不依赖**仅调试构建才返回的 `get_payment.routers`。依据 `rpc/channel.rs:703-706` 与 `channel.rs:7908-7914`，`list_channels` 返回的 `local_balance` / `remote_balance` 为 `to_local_amount` / `to_remote_amount`，**尚未扣除**未结算的 `offered_tlc_balance` / `received_tlc_balance`（仅在结算后永久转移）。`pending_tlcs` 可能在取消或失败后保留 `RemoveAckConfirmed` 记录直至下一次承诺更新，因此统计"活跃 TLC 数量"时须排除 `RemoveAckConfirmed`（锁定阶段校验 `Outbound/Committed` 与 `Inbound/Committed`）。每条用例在发款前分别对各参与方通道快照 `L0`/`R0` 与 `channel_outpoint`，发款后独立校验双方（及中继方）的 `state`、`local_balance`、`remote_balance`、`offered_tlc_balance`、`received_tlc_balance`、活跃 `pending_tlcs`、无 `shutdown_transaction_hash`/`failure_detail` 及无新增关闭通道。
- **双端与中继手续费口径**：两跳 `A - B - C` 上 `1 CKB`（`10^8 shannon`）按费率 `r`（百万分比）计算的转发费为 `fee = (amount * r + 999_999) // 1_000_000`（默认 `r = 1000` 时 `fee = 100_000 shannon = 0.001 CKB`）。`send_payment` 未传 `max_fee_rate` 时默认 `5/1000`（`0.5%`），且 `max_fee_amount` 与之取较小值。
- **耗时预算**：通道就绪与图同步上限 `120s`，单次批量 125 笔锁定等待上限 `180s`（250 笔上限 `240s`），单笔付款终态/释放/结算/取消等待上限 `60s`，节点重启与重连等待上限 `120s`，日志刷新等待上限 `10s`。全部场景均不依赖编译期 `CHECK_CHANNELS_INTERVAL` 或默认 TLC 到期时间（`4h`/`24h`）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `PCR-01` | - [x] 在 `A - B` 单条 `1,000 CKB` 公开通道（默认上限 125）双端就绪并记录基线 `L0`/`R0` 后，`B` 创建 125 张 `1 CKB` 持单发票，`A` 连续发起 125 笔自动路由 `send_payment`（跨过旧 #91 截断点至 #125）；待双端全部锁定后，`B` 结算 1 张并取消 1 张，待两笔终态及活跃 TLC 降至 123 后，`A` 再新发 2 笔 `1 CKB` 持单付款（预计 2–3 分钟，上限 6 分钟） | **125 笔锁定阶段**——`A` 侧：125 笔 `send_payment` 均不被拒绝且 `get_payment` 为 `Inflight`，`local_balance == L0`、`remote_balance == R0`、`offered_tlc_balance == 125 CKB`、`received_tlc_balance == 0`，活跃 `Outbound/Committed` TLC 共 125 条；`B` 侧：125 张 `get_invoice` 为 `Received`，`remote_balance == L0`、`local_balance == R0`、`received_tlc_balance == 125 CKB`、`offered_tlc_balance == 0`，活跃 `Inbound/Committed` TLC 共 125 条；双方均 `ChannelReady` 且无关闭通道。**释放与补发阶段**——结算笔 `A` 为 `Success`（原像匹配）、`B` 发票 `Paid`；取消笔 `A` 为 `Failed`（含 `InvoiceCancelled`）、`B` 发票 `Cancelled`；新发 2 笔均在 `A` 为 `Inflight`、`B` 为 `Received`；双端活跃 `Committed` TLC 恢复为 125 条、在途余额恢复 `125 CKB`，`A.local_balance == B.remote_balance == L0 - 1 CKB`，`A.remote_balance == B.local_balance == R0 + 1 CKB` | 单通道仍因在途衰减在第 91 笔被剪枝；或结算/取消后槽位与在途计数未扣减、余额计算错乱 | P0 |
| `PCR-02` | - [x] 在 `A - B - C` 两条 `1,000 CKB` 公开通道（`A-B`、`B-C` 均默认上限 125、默认费率 `1000`）四端就绪且图同步后，`C` 创建 125 张 `1 CKB` 持单发票，`A` 连续发起 125 笔自动路由 `send_payment`（跨过旧两跳 30 笔重复叠乘阈值直至 125 笔）；待全量锁定后，`C` 结算 1 张并取消 1 张，待两笔终态后 `A` 再补发 2 笔 `1 CKB` 持单（预计 3–5 分钟，上限 8 分钟） | **125 笔锁定阶段**——`A` 侧 125 笔 `get_payment` 为 `Inflight`，`C` 侧 125 张 `get_invoice` 为 `Received`；`A-B` 双端（`A` 与 `B`）各有 125 条活跃 `Committed` TLC 且在途余额均为 `125 * (1 CKB + fee)`；`B-C` 双端（`B` 与 `C`）各有 125 条活跃 `Committed` TLC 且在途余额均为 `125 CKB`；三端四视角均 `ChannelReady`、无关闭通道且 `local_balance`/`remote_balance` 等于基线。**释放与补发阶段**——结算与取消终态在 `A`/`C` 各自匹配；补发 2 笔均成功锁定，四视角活跃 `Committed` TLC 恢复 125 条；`A-B` 永久转移 `1 CKB + fee` 至 `B`，`B-C` 永久转移 `1 CKB` 至 `C`（`B` 净赚 `fee`），取消笔未扣减任何一方 | 多跳仍跨跳重复叠乘下游在途计数导致在第 31 笔或满额前被剪枝；或中继结算/取消后计数与手续费不守恒 | P0 |
| `PCR-03` | - [x] 在 `A - B` 单条 `1,000 CKB` 公开通道上先锁定 125 笔 `1 CKB` 持单并确认双端均 `Committed`；`B` 新建第 126 张 `1 CKB` 持单发票，`A` 调用 `send_payment` 并等待终态；随后 `B` 结算 1 笔 `1 CKB` 既有持单释放 1 个槽位，在未重启且未等待衰减的同进程内，`A` 依次向 `B` 发送 1 笔 `1 CKB` 普通发票付款与 1 笔 `2 CKB` 普通发票付款（预计 2–3 分钟，上限 6 分钟） | **不变预期**——第 126 笔在 `60s` 内进入终态 `Failed`（不无限重试、不卡死），`A`/`B` 通道保持 `ChannelReady` 且无强关；原有 125 笔仍 `Inflight`/`Received`，双端活跃 `Committed` TLC 仍 125 条、在途余额仍 `125 CKB`，`B` 第 126 张发票保持 `Open`；结算 1 笔后 `1 CKB` 新付款 `Success` 且双端余额按 `1 + 1 = 2 CKB` 永久转移。**待确认**：`PCR-03` 第 126 笔是否接受当前实现行为——(1) `send_payment` 先返回 `Created` 且 `get_payment.failed_error` 被重试改写为 `PathFind error: no path found`（掩盖 `TlcNumberExceedLimit`），还是要求暴露具体满槽错误；(2) 释放 1 笔 `1 CKB` 后同进程 `2 CKB` 付款因 `PaymentHistory` 记录 `fail_amount` 而失败（现行观察），还是要求成功 | 满槽第 126 笔死循环重试、破坏既有 125 笔持单或触发强关；以及未明确满槽错误透出与历史污染的契约 | P0 |
| `PCR-04` | - [x] 在 `A - B` 间开两条等额 `1,000 CKB` 公开通道 `ch1`、`ch2`；先用 `build_router` + `send_payment_with_router` 精准锁定 `ch1 = 95`、`ch2 = 94` 笔 `1 CKB` 持单（双端 `Committed`）后，`A` 发 1 笔自动路由 `1 CKB` 持单；再定向在 `ch2` 补 1 笔形成 `ch1 = 95`、`ch2 = 96` 并待 `Committed`，`A` 发 1 笔自动路由 `1 CKB` 持单；随后定向补齐至 `ch1 = 125`、`ch2 = 124` 并待 `Committed`，`A` 再发 1 笔自动路由 `1 CKB` 持单（预计 4–6 分钟，上限 10 分钟） | **第 1 次自动探测（95 vs 94）**落在 `ch2`（双端 `ch1 = 95`、`ch2 = 95`）；**第 2 次自动探测（95 vs 96，反向对称）**落在 `ch1`（双端 `ch1 = 96`、`ch2 = 96`）；**第 3 次自动探测（125 vs 124）**落在 `ch2`（双端 `ch1 = 125`、`ch2 = 125`，合计 250 笔 `Inflight`/`Received`，在途各 `125 CKB`）；三条探测均以双端 `list_channels` 活跃 `Committed` TLC 集合与 `offered_tlc_balance`/`received_tlc_balance` 增量独立证明，`A` 节点 `error` 日志无 `TlcNumberExceedLimit`，双方 `local_balance`/`remote_balance` 等于基线且均 `ChannelReady` | 超过 90 笔后并行通道失去优先分流到更空闲通道的能力、仅靠 outpoint 顺序掩盖分流缺陷，或无法利用双通道 250 笔总槽位 | P0 |
| `PCR-05` | - [x] 在 `A - B` 间两条 `1,000 CKB` 公开通道 `ch1`、`ch2` 上分别定向锁定 125 笔 `1 CKB` 持单（共 250 笔，双端均 `Committed`）；`B` 新建第 251 张 `1 CKB` 持单发票，`A` 发起自动路由 `send_payment` 并等待终态（预计 4–6 分钟，上限 10 分钟） | **不变预期**——`A` 侧第 251 笔在 `60s` 内进入终态 `Failed`（不无限在 `ch1`/`ch2` 间振荡重试），`B` 侧第 251 张发票保持 `Open`；`ch1` 与 `ch2` 在双端仍各为 125 条活跃 `Committed` TLC、在途余额各 `125 CKB`，`local_balance`/`remote_balance` 不变，均保持 `ChannelReady` 且无强关。**待确认**：`PCR-05` 第 251 笔终态 `failed_error` 被覆盖为 `PathFind error: no path found` 以及两条通道均被写入 `fail_amount = 1 CKB` 历史记忆的行为是否作为现行契约接受（同 `PCR-03`） | 并行通道双满后在两条通道间无限重试、错误扣减既有 250 笔持单或触发强关 | P1 |
| `PCR-06` | - [x] 在 `A - B - C` 两条 `1,000 CKB` 公开通道（`ab`、`bc1`）就绪后，`A` 向 `C` 发送 60 笔 `1 CKB` 持单（跨过旧两跳 30 笔阈值，`ab = 60`、`bc1 = 60`），`B` 直接向 `C` 发送 65 笔 `1 CKB` 持单（`bc1` 达到 125 满槽，而 `A` 仅感知自身 60 笔）；待全量 `Committed` 后，`C` 新建 1 张 `1 CKB` 持单发票并由 `A` 发起自动路由 `send_payment`；待失败且 `ab` 活跃 TLC 回归 60 后，重启 `A`（保留原数据目录）再观察 `B` 结算 1 笔直发持单后 `A` 发送 `1 CKB` 的结果（预计 3–5 分钟，上限 8 分钟） | **不变预期**——`A` 第 61 笔在 `60s` 内变为 `Failed`，`C` 该发票保持 `Open`；`ab` 双端仍为 60 条活跃 `Committed` TLC（`60 * (1 CKB + fee)`，允许残留 `RemoveAckConfirmed` 失败记录），`bc1` 双端仍为 125 条活跃 `Committed` TLC（`125 CKB`）；三端四视角均 `ChannelReady` 且无强关、`local_balance`/`remote_balance` 不变。**待确认**：`PCR-06` 下游 `bc1` 满槽返回洋葱 `TemporaryChannelFailure` 后，`A` 持久化记录远端 `bc1` 的 `fail_amount = 1 CKB`（重启 `A` 不清理），且终态错误被覆盖为 `no path found`，是否接受重启 `A` 后在 `bc1` 已释放 1 槽时 `A` 短时间内发 `1 CKB` 仍被拦截（现行观察），还是要求可立即成功 | 下游中继通道满槽时发起端或中继端强关通道、破坏在途 60/125 笔持单，或未明确远端历史持久化污染的预期 | P1 |
| `PCR-07` | - [x] 在 `A - B - C` 中 `A - B` 开单通道 `ab`（`1,000 CKB`），`B - C` 开两条并行通道 `bc1`（`1,000 CKB`，费率 `1,000` 即 `1 CKB` 收 `0.001 CKB`）与 `bc2`（`1,000 CKB`，费率 `4,000` 即 `0.004 CKB`），`tlc_expiry_delta` 相同；`A` 定向经 `ab -> bc1` 锁定 124 笔 `1 CKB` 持单（双端 `Committed`，此时 `bc1` 距离惩罚增量 `≈ 0.01097 CKB`）；随后依次向 `C` 发起 3 笔 `1 CKB` 自动路由普通发票付款（每笔结清后再发下一笔）：(a) `max_fee_amount = 0.005 CKB`（默认 `max_fee_rate = 5`）；(b) `max_fee_amount = 0.002 CKB`；(c) `B` 调用 `update_channel` 将 `bc2` 费率调高至 `20,000`（`0.02 CKB`）并待 `A` 图同步后，以 `max_fee_amount = 0.03 CKB`、`max_fee_rate = 50` 发款（预计 3–5 分钟，上限 9 分钟） | 三笔均 `Success`、`C` 对应发票均 `Paid`、原有 124 笔持单不受影响且三端四视角保持 `ChannelReady`。(b) 必然选低费繁忙的 `bc1`（`get_payment.fee == 0.001 CKB`，`bc1` 双端余额永久转移 `1 CKB`、`bc2` 不变）。**待确认**：`PCR-07` 费用权衡公式——(a) 费差 `0.003 CKB < 0.01097 CKB` 且未超预算时选较贵空闲的 `bc2`（`fee == 0.004 CKB`，`bc2` 转移 `1 CKB`、`bc1` 不变）；(c) 费差 `0.019 CKB > 0.01097 CKB` 时继续选繁忙低费的 `bc1`（`fee == 0.001 CKB`，`bc1` 转移 `1 CKB`、`bc2` 不变）——是否确认为期望产品规则 | 高费空闲路径超出 `max_fee_amount` 未过滤并导致付款失败或超额扣费；或在途惩罚未与手续费权重正确联立 | P1 |
| `PCR-08` | - [x] 在 `A - B` 间开两条并行公开通道 `ch1`（`A` 出资 `1,200 CKB`）与 `ch2`（`A` 出资 `500 CKB`）；`A` 定向在 `ch1` 锁定 125 笔 `1 CKB` 持单（双端 `Committed`，此时 `ch1` 剩余可用流动性仍高于 `ch2`）；先执行基线探测 (a)：`A` 发 1 笔 `1 CKB` 自动路由普通付款并等结清；再执行 (b)：`A` 调用 `disconnect_peer` 断开 `B` 后重新 `connect_peer` 至双端 `ChannelReady`，发 1 笔 `1 CKB` 自动路由普通付款；最后执行 (c)：重启 `A`（保留原数据目录）至双端 `ChannelReady`，再发 1 笔 `1 CKB` 自动路由普通付款（预计 3–5 分钟，上限 9 分钟） | **不变预期**——(a)(b)(c) 三笔付款均在 `60s` 内 `Success`、`B` 发票 `Paid`，且均落在 `ch2`（每笔后 `ch2` 双端永久转移 `1 CKB`，`ch1` 仍为 125 条活跃 `Committed` TLC、在途 `125 CKB`、余额不变）；基线 (a) 期间 `A` 日志不新增 `TlcNumberExceedLimit`；断连重连与重启后 125 笔持单无丢失、无强关。**待确认**：`PCR-08` 在 (b) 断连重连与 (c) 重启后，因内存态在途计数清零且 `ch1` 剩余流动性更高，首轮尝试先命中满槽 `ch1`（`A` 的 `error` 日志各新增 1 条 `TlcNumberExceedLimit` 且写入 `ch1` 历史）再经 20ms 重试切到 `ch2` 成功，该行为是否作为现行已知限制接受 | 125 满槽配 0 空闲备选时未直接分流；或重启/断连重连清零计数后导致付款卡死失败、丢失既有持单 | P1 |
| `PCR-09` | - [x] 在 `A - B` 单条 `1,000 CKB` 公开通道上锁定 100 笔 `1 CKB` 持单（跨过旧 90 笔阈值，双端 `Committed`）；`A` 连续 2 次对 `B` 的新 `1 CKB` 发票调用 `send_payment(dry_run=true)`；随后 `A` 分别以传 `channel_outpoint` 与不传 `channel_outpoint` 调用 `build_router(hops_info=[{pubkey: B}], amount=1 CKB)`（预计 2 分钟，上限 5 分钟） | `A` 两次 `dry_run` 均成功返回（不报 `no path found`），`get_payment` 查无试算支付记录；`build_router` 两次调用均成功返回有效单跳路由；`A`/`B` 双方 `list_channels` 活跃 `Committed` TLC 仍精确为 100 条、`offered_tlc_balance`/`received_tlc_balance` 仍精确为 `100 CKB`、`local_balance`/`remote_balance` 不变，无新增通道或强关 | `dry_run` 漏改仍剪枝或错误写入/残留支付会话与在途计数；或 `build_router` 受高在途计数误拒 | P2 |
| `PCR-10` | - [x] 4 节点（`A, B, C, D`）菱形多阶段综合场景（5 条 `1,200 CKB` 公开通道，默认上限 125，先推送双向流动性并记录基线）：Stage 1 仅建 3 跳链 `ab`（`1,000` ppm）、`bc`（`1,000` ppm）、`cd`（`C->D` `3,000` ppm、`D->C` `1,000` ppm），`A` 自动路由向 `D` 锁定 46 笔 `1 CKB` 持单（破旧 3 跳 15 笔阈值）；Stage 2 加开 `ac`（`1,000` ppm）与 `bd`（`1,000` ppm），`A` 定向经 `A->C->B->D` 锁 50 笔（`A` 侧 `bc` 双向合计 `96 > 90`），`D` 自动路由反向向 `A` 锁 20 笔，`B` 直发 `bd` 75 笔与 `bc` 79 笔填满双通道 125 槽后，`A` 自动路由发 `1 CKB` 与 `5 CKB` 普通付款；Stage 3 交错结算 10 笔、取消 10 笔 `A->D` 持单（两条 3 跳路各 5 结 5 取）与 `D->A` 5 结 5 取，同时补发 10 笔 `1 CKB` 与 1 笔 `5 CKB` 普通付款；Stage 4 依次重启 `B` 与 `A`（保留数据目录）恢复连接与内存图后补发 1 笔 `1 CKB` 普通付款，再将全部剩余持单约一半结算、一半取消（预计 3–6 分钟，上限 12 分钟） | **Stage 1**：46 笔全部锁定（`A` `Inflight`、`D` `Received`，`ab`/`bc`/`cd` 六视角各 46 条活跃 `Committed` TLC）。**Stage 2**：`A->C->B->D` 50 笔与 `D->A` 20 笔全量锁定且与独立费率一致，`bd` 与 `bc` 正向均达 125 满槽；`A` 的 `1 CKB` 与 `5 CKB` 普通付款均在 `60s` 内 `Success` 且自动故障切换至 `A->C->D`（`fee` 分别对应 `3,000` ppm，即 `0.003 CKB` 与 `0.015 CKB`）。**Stage 3**：30 笔持单结算/取消终态在双端各自匹配，11 笔新增普通付款全部 `Success`、`D` 侧 `Paid` 且手续费匹配四条无环路径独立费率表。**Stage 4**：重启 `B` 与 `A` 后全部通道恢复 `ChannelReady`，补发 `1 CKB` 付款 `Success`；全量清仓后全网 5 条通道 10 视角均 `ChannelReady`、无关闭通道、无残留活跃 TLC、在途余额均为 `0`，且每条通道双端 `local_balance`/`remote_balance` 严格等于 `基线 ± 净转账 ± 中继手续费` | 三跳高并发重复叠乘回归、双向共享跨链合并计数干扰、双主路满槽无法故障切换、高负载交错清分错账，或中继/发起端重启后丢失持单与账本不守恒 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 在途 TLC 计数衰减与路径剪枝
  - 唯一可用路径不再因在途计数衰减被剪枝（`0.01` 仅作用于历史概率）
    - 直连单通道跨越旧 90 笔阈值至 125 笔并发，且结算/取消后可释放复发：PCR-01 [primary] -> SPEC-01, SPEC-06
    - 两跳单链路跨越旧 30 笔重复叠乘阈值至 125 笔并发，且结算/取消后可释放复发：PCR-02 [primary] -> SPEC-01, SPEC-06
    - 试算付款 `dry_run=true` 在高在途（100 笔）下不被剪枝且不产生副作用：PCR-09 [ref] -> SPEC-01, SPEC-08
    - 三跳单链路跨越旧 15 笔重复叠乘阈值（46 笔）及菱形双主路满槽故障切换、交错清分与重启：PCR-10 [primary] -> SPEC-01, SPEC-03, SPEC-04, SPEC-05, SPEC-06, SPEC-08
    - 三跳及以上单链路跨跳非重复叠乘的精确内部权重公式：[not_applicable] — 不符合用例偏好：端到端三跳并发已由综合场景覆盖，精确距离与堆元素概率公式依赖内部状态，应在 Fiber Rust 单元层验证。
  - 在途惩罚指数 `500` 封顶与数值边界
    - `499` vs `500` 区分与 `500` vs `501` vs `1000` 饱和平台期 tie-breaking：[not_applicable] — 不符合用例偏好：单通道上限 125 且黑盒无法观测内部距离比较，应在 Fiber Rust 单元层验证（对应 SPEC-02）。
    - `probability = 0.01` 与 `exponent = 500` 下 `distance_penalty`（约 `2.61e16`）及 `weight + distance_penalty` 逼近 `u128::MAX` 的极限 xUDT 溢出 / `f64` 精度舍入：[not_applicable] — 不符合用例偏好：需构造极端 `u128` 金额与精确低概率，应在 Fiber Rust 单元层验证（对应 SPEC-02）。
    - 累加器 `pending_count.checked_add` 触达 `usize::MAX` 溢出分支与 `wasm32` 32 位构建：[not_applicable] — 不符合用例偏好：真实节点无法创建 `usize::MAX` 笔在途 TLC，应在 Rust 单元层验证（对应 SPEC-02）。
  - 历史概率剪枝阈值（`DEFAULT_MIN_PROBABILITY = 0.01`）保留
    - `0.009999` 剪枝、`0.01` 保留、低历史概率（如 `0.01~0.5`）叠加高在途计数，以及 `0.0`/负数/`NaN` 边界：[not_applicable] — 不符合用例偏好：公开接口无法稳定注入精确历史概率或 `NaN`，应在 Fiber Rust 单元层验证（对应 SPEC-07）。
  - 多路径在途惩罚分流与费用权衡
    - 并行直连等费通道高在途分流（`95 vs 94`、`95 vs 96` 反向对称、`125 vs 124` 至 250）：PCR-04 [primary] -> SPEC-01, SPEC-03
    - 并行直连通道满槽避让（`125 vs 0` 基线）：PCR-08 [ref] -> SPEC-03
    - 两跳多通道费用与在途惩罚权衡，及 `max_fee_amount` 超限过滤回退至繁忙低费通道：PCR-07 [primary] -> SPEC-01, SPEC-04
    - 菱形/双向共享跨链合并计数（单边 `<= 50`、双向合计 `96 > 90`）叠加反向在途端到端验证：PCR-10 [ref] -> SPEC-01, SPEC-03
    - 菱形/双向远端通道合并计数（`pending_count` 不区分 `SentNode`）的距离惩罚精确差值：[not_applicable] — 不符合用例偏好：改动后不再剪枝，仅产生内部距离惩罚偏移，定量差值应在 Rust 单元层验证。
  - 满槽（第 126 笔及超过限额）通道层拒绝与副作用
    - 直连单通道 125 满槽后第 126 笔失败、不死循环及 `PaymentHistory` 污染影响（含释放 `1 CKB` 后发 `1 CKB` 与 `2 CKB`）：PCR-03 [primary] -> SPEC-05
    - 并行直连通道双满（`125 vs 125`）后第 251 笔终止失败、不振荡死循环：PCR-05 [primary] -> SPEC-05
    - 两跳下游 `B - C` 联合占满 125（`A` 发 60 + `B` 直发 65）时 `A` 第 61 笔失败与远端历史持久化：PCR-06 [primary] -> SPEC-05
    - 四节点菱形下 `bd`/`bc` 双主路满槽自动故障切换至 `A->C->D` 备选路：PCR-10 [ref] -> SPEC-05, SPEC-04
    - 协商 `max_tlc_number_in_flight < 125`（如 `10`）的基础限额拒绝：[not_applicable] — 不符合用例偏好：已有 `test_cases/fiber/devnet/open_channel/test_max_tlc_number_in_flight.py` 覆盖，且 PR #1886 未改动通道限额校验逻辑。
    - 历史失败衰减恢复（约 20.8 分钟 `cannot_send` 翻倍）：[not_applicable] — 不符合用例偏好：受编译期 30 分钟衰减常数约束且为既有历史逻辑，耗时过长不纳入常规回归。
  - 关联入口与运行态计数生命周期
    - `send_payment(dry_run=true)` 与 `build_router` 在 100 笔在途下可用且不写副作用：PCR-09 [primary] -> SPEC-01, SPEC-08
    - 断连重连与节点重启清零内存态在途计数后，并行满槽/空闲通道改道成功：PCR-08 [primary] -> SPEC-08, SPEC-05
    - 四节点菱形中继与发起端依次重启后的通道恢复、路由与全量清仓 10 视角守恒：PCR-10 [ref] -> SPEC-06, SPEC-08
    - `AddTlcResult` 返回前并发发款的极短异步计数竞态窗口：[not_applicable] — 不符合用例偏好：缺少公开同步屏障，无法稳定复现。
    - MPP 分片在满槽后的二分降额重探：[unanalysed] — 本批仅审计调用点（`graph.rs:1394-1412` 存在 `binary_find_path_in_range` 缩额重探，受 `max_parts * 3` 约束）；下一步若需覆盖，阅读 `reviews/mpp-payment-recovery.md` 后单开切片。
    - Trampoline 转发、私有 `hop_hints` 末跳与 `allow_self_payment` 环路在 `> 90` 并发下的组合：[unanalysed] — 本批已确认均经 `find_path` / `eval_and_update`（`allow_self_payment` 末跳回边不计在途惩罚）；下一步若需覆盖，分别基于 `test_cases/fiber/devnet/trampoline_routing/` 与 `send_payment/params/` 展开。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：仅凭在途 TLC 计数衰减不再剪枝唯一可用路径
- Condition: 通道满足容量、流动性、启用状态、到期时间与手续费上限约束，且纯历史路径概率 `probability >= 0.01`（无历史记录时默认 `1.0`）；路径上累计在途计数 `pending_count` 达到或超过旧阈值（直连 `>= 90`，两跳单链路 `>= 30` 且未触发 `usize::MAX` 溢出）。
- Expected: 寻路仅用纯历史概率 `probability` 与 `0.01` 比较，不因在途计数衰减提前剔除该边，且向下游/上游传播的 `NodeHeapElement.probability` 保持纯历史概率（不再跨跳重复叠乘下游 `pending_count`）。单条直连与两跳单链路均可路由至默认上限 125 笔并发在途。
- Observable: `send_payment` 不在寻路阶段因 `PathFind error: no path found` 拒绝，付款进入 `Inflight`，收款方发票进入 `Received`，各参与方 `list_channels` 显示对应数量的活跃 `Committed` TLC 与在途余额；`dry_run=true` 亦正常返回路由估算。
- Basis: [PR #1886](https://github.com/nervosnetwork/fiber/pull/1886)、[Issue #1875](https://github.com/nervosnetwork/fiber/issues/1875)、`crates/fiber-lib/src/fiber/graph.rs` L2225-2254、L2288。
- Source: explicit
- Testing: required

### SPEC-02：在途惩罚指数封顶于 `500` 以约束距离惩罚在 `u128` 范围内
- Condition: `eval_and_update` 评估 `pending_count > 0` 且 `probability >= 0.01` 的边；累计 `pending_count` 通过 `checked_add` 计算。
- Expected: 计算 `effective_probability` 时指数取 `pending_count.min(500) as i32`，底数为 `0.95`；在 `probability = 0.01`、`exponent = 500` 时 `distance_penalty` 有界（约 `2.611866e16`），不会单因高 `pending_count` 触发 `f64` 下溢到 `0.0` 或 `distance_penalty` 溢出 `u128::MAX`；超过 `500`（如 `501`、`1000`）时惩罚与 `500` 相同，按既有严格小于比较与入边排序 tie-break；若 `checked_add` 或极端 `u128` 下的 `weight + distance_penalty` 溢出，该边被跳过。
- Observable: 仅在内部图寻路单测中可直接观察 `find_path` 返回 `Ok`/`Err` 及路径选择；公开黑盒接口不可直接观察 `>= 500` 单边计数或 `distance` 数值。
- Basis: [PR #1886](https://github.com/nervosnetwork/fiber/pull/1886)、`crates/fiber-lib/src/fiber/graph.rs` L49-52、L2239-2275、L2944-2963、`crates/fiber-lib/src/utils/arithmetic.rs` L87-95。
- Source: explicit
- Testing: not_tested — 不符合本仓库黑盒用例偏好：500 指数封顶、499/500/501 边界与 u128/f64 极值依赖构造超单通道上限 125 的在途计数或极端金额，应在 Fiber 上游 Rust 单元层验证。

### SPEC-03：等成本并行路径上高在途计数仍优先分流至更空闲路径
- Condition: 同一对节点间存在多条可用并行直连通道（初跳 `fee = 0`、`expiry_delta = 0`，即 `weight = 0`），历史概率相同，且在途计数互不相等（即使均 `>= 90` 或一方已达 125 满槽），且 `GraphChannelStat` 反映了这些在途尝试。
- Expected: `effective_probability` 仅输入距离计算函数，在途计数更低的通道距离严格更小，因此自动路由优先选择在途笔数更少的通道（与通道创建顺序和 outpoint 顺序无关）。
- Observable: 自动路由 `send_payment` 后，双端 `list_channels` 中较空闲通道的活跃 TLC 数量与在途余额（或结算后余额）增加，较繁忙通道保持不变。
- Basis: [PR #1886](https://github.com/nervosnetwork/fiber/pull/1886)、`crates/fiber-lib/src/fiber/graph.rs` L2249-2281、L2675-2700、L2944-2963。
- Source: explicit
- Testing: required

### SPEC-04：多跳中在途惩罚与手续费权重共同比较且受手续费上限过滤
- Condition: 两跳链路 `A - B - C` 中 `B - C` 存在费率不同的两条并行通道 `bc1`（繁忙低费）与 `bc2`（空闲较高费），相同 `tlc_expiry_delta`，且 `A` 已知 `bc1` 的在途计数（例如 `124` 笔，距离惩罚增量约 `1,097,173` shannon）。
- Expected: 超出 `min(max_fee_amount, ceil(amount * max_fee_rate / 1000))` 的边在 `eval_and_update` 前被直接跳过，从而回退至繁忙低费的 `bc1`；均在手续费上限内时，比较 `weight + distance_penalty`，费差小于距离惩罚增量时选 `bc2`，费差大于距离惩罚增量时仍选 `bc1`。
- Observable: `get_payment.fee`、各参与方 `list_channels` 中 `bc1` 与 `bc2` 的余额变化及付款终态 `Success`。
- Basis: 源码观察 `crates/fiber-lib/src/fiber/graph.rs` L2268-2275、L2733-2749、L2927-2963 与 `crates/fiber-lib/src/fiber/payment.rs` L51-52、L462-469。
- Source: observation
- Testing: required

### SPEC-05：满槽后由通道层拒绝并终止，且记录现行错误覆盖与历史写入行为
- Condition: 通道发送方向在途 TLC 数量已达到 `remote_constraints.max_tlc_number_in_flight.min(125)`（直连单通道 125、并行双通道各 125，或两跳下游 `B - C` 合计 125），发起新付款。
- Expected: `ChannelActor` 在 `check_tlc_limits` 以 `TlcNumberExceedLimit` 拒绝，映射为 `TemporaryChannelFailure`；付款不会无限重试（受历史剪枝与 `DEFAULT_PAYMENT_TRY_LIMIT = 5` 约束），不触发通道强关，不破坏既有在途持单，收款方新发票保持 `Open`。现行实现中，该失败会调用 `fail_pair_balanced` 写入持久化 `PaymentHistory`（`fail_amount = amount`），单通道或全部候选通道满槽时在重试路由失败后将 `get_payment.failed_error` 覆盖为 `Build payment route error: Failed to build route, PathFind error: no path found`（产品契约待人确认）。
- Observable: `send_payment` 返回与 `get_payment` 终态及 `failed_error`、收款方 `get_invoice` 状态、各方 `list_channels` 在途 TLC 数量/余额/状态、节点 `error` 日志（`TlcNumberExceedLimit`），以及释放槽位后同进程再次发送等额/更大额付款的结果。
- Basis: 源码观察 `crates/fiber-lib/src/fiber/channel.rs` L385、L1280-1284、L1338-1343、L3115-3139、L9110-9175，`crates/fiber-lib/src/fiber/history.rs` L298-300、L375-382、L483-520、L632-642，`crates/fiber-lib/src/fiber/payment.rs` L2026-2057、L2207-2217、L2398-2417，`crates/fiber-lib/src/fiber/network.rs` L155、L3911-3947，`crates/fiber-lib/src/errors.rs` L54-55。
- Source: observation
- Testing: required

### SPEC-06：持单结算或取消后释放通道槽位并扣减在途计数
- Condition: 通道上已锁定多笔持单付款（直连或两跳达到 125 笔），随后收款方对部分发票调用 `settle_invoice` 或 `cancel_invoice`。
- Expected: 对应尝试终结后，`PaymentActor` 调用 `record_attempt_success` 或 `record_attempt_fail*` 释放 `GraphChannelStat` 中的 `pending_count`（`saturating_sub(1)`），通道层同步释放槽位；结算笔永久转移金额（及中继费），取消笔不扣减金额；释放出的槽位可立即用于新的持单付款。
- Observable: 发起方 `get_payment`（`Success` 含原像或 `Failed` 含 `InvoiceCancelled`）、收款方 `get_invoice`（`Paid`/`Cancelled`）、各方 `list_channels` 活跃 TLC 数量与余额，以及新发持单付款重新锁定至 125 笔。
- Basis: [Issue #1875](https://github.com/nervosnetwork/fiber/issues/1875)、`crates/fiber-lib/src/fiber/graph.rs` L309-316、L1183-1245、`crates/fiber-lib/src/fiber/payment.rs` L2486-2534。
- Source: explicit
- Testing: required

### SPEC-07：纯历史概率低于 `0.01` 仍被剪枝且不接受非法概率
- Condition: `eval_and_update` 在检查 `pending_count` 之前计算 `probability = cur_probability * history.eval_probability(...)`。
- Expected: `probability < 0.01`（如 `0.0`、`0.009999`）的边直接被跳过；`probability == 0.01` 时保留并继续计算 `effective_probability`；`history.eval_probability` 仅返回 `[0.0, 1.0]` 内有限值（不会返回 `NaN` 或负数）。
- Observable: 仅在内部图寻路单测中可直接构造精确 `0.009999`/`0.01` 与低概率叠加高在途计数。
- Basis: [PR #1886](https://github.com/nervosnetwork/fiber/pull/1886)、`crates/fiber-lib/src/fiber/graph.rs` L48、L2225-2237、L2949-2955、`crates/fiber-lib/src/fiber/history.rs` L591-616、L716-731。
- Source: explicit
- Testing: not_tested — 不符合本仓库黑盒用例偏好：精确历史概率阈值（0.009999/0.01）、低历史概率叠加高在途计数及 NaN/负数边界无法通过公开黑盒接口稳定注入，应在 Fiber 上游 Rust 单元层验证。

### SPEC-08：关联入口一致性与运行态在途计数的易失性
- Condition: (1) 通道处于高在途状态（如 100 笔）时调用 `send_payment(dry_run=true)` 或 `build_router`；(2) 并行通道中 `ch1` 已满 125 笔且剩余流动性高于空闲的 `ch2`，发起方执行 `disconnect_peer` + `connect_peer` 或重启节点后发起新付款。
- Expected: `dry_run=true` 读取实时 `GraphChannelStat` 叠加层（因此不被剪枝）且不落库、不递增全局在途计数；`build_router` 走 `build_path`，完全不读取 `GraphChannelStat` 且不受在途计数影响。节点重启或断连重连后内存态 `GraphChannelStat` 被清零（既有 125 笔持单保留），新付款首轮按入边排序尝试 `ch1` 失败后再经 20ms 重试切到 `ch2` 成功（该首轮命中行为待人确认）。
- Observable: `dry_run` 与 `build_router` 返回结果、`get_payment` 是否落库、双端 `list_channels`、新付款终态与余额落点，以及节点 `error` 日志中的 `TlcNumberExceedLimit` 次数。
- Basis: 源码观察 `crates/fiber-lib/src/fiber/payment.rs` L2786-2793、`crates/fiber-lib/src/fiber/graph.rs` L271、L585、L669-704、L2971-3109、`crates/fiber-lib/src/fiber/channel.rs` L5806、L7049、L7107、L7225、`crates/fiber-lib/src/rpc/payment.rs` L340-373、`crates/fiber-lib/src/fiber/network.rs` L6672-6691。
- Source: observation
- Testing: required

## Diff → Spec 映射

针对冻结 diff `ee646fd588a24b95d504d45fbd40fb3311cdca42..acfa5d9fd342c93660eb14ae22f2bb63808a3ac0`（3 个文件，7 个 hunk，`+196/-16`）：

| Diff 单元（文件与新行号） | 变更摘要 | 处置状态 | 对应 Spec / 说明 |
| --- | --- | --- | --- |
| `crates/fiber-lib/src/fiber/graph.rs` hunk 1（L49-52） | 新增常量 `PENDING_COUNT_PROBABILITY_DECAY = 0.95`、`MAX_PENDING_COUNT_PENALTY_EXPONENT = 500` 及注释 | `mapped` | `SPEC-02`（指数封顶与 `0.95` 底数） |
| `crates/fiber-lib/src/fiber/graph.rs` hunk 2（L2225-2237） | 去除 `probability` 的 `mut`；将 `if probability < DEFAULT_MIN_PROBABILITY` 剪枝前置到 `pending_count` 读取与衰减之前 | `mapped` | `SPEC-01`、`SPEC-07`（并间接影响 `SPEC-08` 中 `dry_run`） |
| `crates/fiber-lib/src/fiber/graph.rs` hunk 3（L2247-2254） | 改用 `effective_probability = probability * 0.95^min(pending_count, 500)`，不再原地改写 `probability` | `mapped` | `SPEC-01`、`SPEC-02`、`SPEC-03`、`SPEC-05`（满槽后不再被提前剪枝，转由通道层拒绝） |
| `crates/fiber-lib/src/fiber/graph.rs` hunk 4（L2268-2275） | 将 `effective_probability` 传入 `calculate_distance_based_probability`；`NodeHeapElement.probability`（L2288）维持纯历史概率 | `mapped` | `SPEC-01`（多跳不重复叠乘）、`SPEC-03`、`SPEC-04`（与 `weight` 联立比较） |
| `crates/fiber-lib/src/fiber/tests/graph.rs` hunk 1（L11） | 测试文件导入 `SentNode` | `no_behavior_change` | 仅服务新增单测编译，无产品行为变化 |
| `crates/fiber-lib/src/fiber/tests/graph.rs` hunk 2（L3091-3206） | 新增 `test_graph_find_path_high_pending_count_does_not_prune_single_channel` 与 `test_graph_find_path_pending_count_still_prefers_less_busy_channel` | `no_behavior_change` | 上游单测补充，分别验证 `SPEC-01`/`SPEC-02`（注意其直连 `1000` 注释不精确，仅两跳 `2000` 在无封顶时会溢出）与 `SPEC-03`（95 vs 94） |
| `crates/fiber-lib/src/fiber/tests/payment.rs` hunk 1（L12985-13035） | 新增 `test_direct_channel_supports_max_tlc_number_in_flight_hold_payments` | `no_behavior_change` | 上游进程内集成测试，验证 `SPEC-01` 直连 125 笔锁定；未覆盖 #126、释放复发、双端 RPC 余额与多跳 |

注：`behind_by: 1` 的 `ee646fd5..c859956f`（PR #1861，入站 `accept_channel` 参数校验）仅修改 `channel.rs`（+2 行费率校验）、`network.rs` 与 `tests/network.rs`，与本 PR 无代码冲突或路由交互。

## 验证设计

- 独立预期：
  - 并发上限 `125` 来自通道协议常量 `MAX_TLC_NUMBER_IN_FLIGHT = 125` 与 Issue #1875，而非被测寻路函数输出。
  - 余额守恒（`PCR-01`–`PCR-06`、`PCR-08`–`PCR-10`）以发款前各方独立快照 `L0`/`R0` 与发送笔数、金额、原像匹配为独立基准；两跳与三跳转发费（`PCR-02`、`PCR-06`、`PCR-07`、`PCR-10`）按 `(amount * rate + 999_999) // 1_000_000` 逐跳反向独立计算（`PCR-10` 中四条 `A -> D` 无环路径手续费互不相同，用于结合终态 10 视角账本交叉验证路由落点；`D -> A` 反向 20 笔持单在锁定态按 `pending_tlcs` 识别路径后仍以独立费率公式核对各跳金额）。
  - 距离惩罚权衡阈值（`PCR-07`）按独立公式 `penalty = 1900`、`dp(124) - dp(0) = 1,099,073 - 1,900 = 1,097,173 shannon ≈ 0.01097 CKB` 手工推导，并选取远离阈值的费差（`0.003 CKB` 与 `0.019 CKB`）确保判据稳健。
  - `PCR-04` 通过 `95 vs 94` 与反向 `95 vs 96` 两次对称自动探测排除 `outpoint` 顺序导致的假阳性。
- 实际入口与观察：
  - 全部 10 条用例通过真实 `release` 构型 `fnn` 节点的公开 JSON-RPC（`open_channel`、`accept_channel`、`update_channel`、`list_channels`、`graph_channels`、`new_invoice`、`get_invoice`、`settle_invoice`、`cancel_invoice`、`send_payment`、`build_router`、`send_payment_with_router`、`get_payment`、`disconnect_peer`、`connect_peer`）与运维操作（节点重启）驱动。
  - 实际路由落点通过双端（及中继方）`list_channels` 的活跃 `pending_tlcs`（按 `payment_hash` 与通道 `channel_outpoint` 核对）和余额变化独立证明，不依赖 debug-only `get_payment.routers`；断连重连与重启后的内存路由图同步通过 `build_router` 探测确认（`graph_channels` 读取持久化广播存储，不会在 `disconnect_peer` 后立即移除公开通道）；另辅助检查节点日志中的 `TlcNumberExceedLimit` 以区分“直接避开满槽通道”与“命中满槽后重试改道”。
  - 自动化用例全部落位于 [test_pending_tlc_path_pruning.py](../../test_cases/fiber/devnet/send_payment/path/test_pending_tlc_path_pruning.py)（已被 `Makefile` 与 `.github/workflows/fiber.yml` 的 `fiber_test_send_payment_params_path` 覆盖），保持既有 [test_max_tlc_number_in_flight.py](../../test_cases/fiber/devnet/open_channel/test_max_tlc_number_in_flight.py) 不变。
- 证明边界：
  - 本批用例属于**真实节点黑盒 JSON-RPC 集成层**，证明端到端路由、通道层限额拒绝、双端账本一致性、计数释放及重启/断连恢复行为；不能证明 `>= 500` 指数封顶、`u128` 极值溢出、精确 `0.009999`/`0.01` 概率阈值、`NaN` 边界、多跳内部 `distance` 值或 20.8 分钟衰减曲线，这些项需在 Phase 2 于 Fiber Rust 单元层补证。
  - 若在 `PCR-01`/`PCR-02` 的前置锁定阶段即因 CKB `< v0.209.0` 导致通道公告校验失败或图未同步，属于环境前置未就绪而非 PR #1886 功能失败。
  - Phase 2 验收建议在隔离构建的 `ee646fd5`（base）与 `acfa5d9f`（head）release `fnn`（搭配 CKB `>= v0.209.0`）上对 `PCR-01`/`PCR-02` 做一次红绿对照（确认 base 在直连第 91 笔与两跳第 31 笔失败，head 达 125 笔），正式合入仓库的回归测试仅使用项目标准 `CURRENT_DEV` 配置。
