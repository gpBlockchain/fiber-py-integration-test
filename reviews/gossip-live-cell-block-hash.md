# Gossip 通道公告复用 `get_live_cell` 区块哈希校验

## 导读

- **这个改动要做什么**：节点校验远端公开通道公告时，如果链上资金 cell 仍存活，直接通过 `get_live_cell` 获取输出、数据与所在区块哈希并查询区块头时间戳，不再额外调用 `get_transaction`；已关闭或已花费的通道保留 `get_transaction` 回退路径，以推进主动同步游标；瞬态链上 RPC 故障期间延后校验并在恢复后自动补齐。
- **行为变化**：改动前，每条公开通道公告都会调用 `get_transaction` 查询完整资金交易；改动后，CKB 与 xUDT 存活公开通道的被动广播和主动同步对远端资金交易的 `get_transaction` 调用降为 0，仅依赖 `get_live_cell(with_data=true)` 与 `get_header` 即可还原容量、UDT 金额与建链时间戳并完成多跳付款，要求 CKB 节点版本 `>= v0.209.0`。适用于包含 [nervosnetwork/fiber#1842](https://github.com/nervosnetwork/fiber/pull/1842) 的 FNN（`v0.11.0-rc3` 及之后版本）。
- **最怕出什么问题**：存活公开 CKB 或 xUDT 通道仍退化调用 `get_transaction`、容量或时间戳解析错误导致多跳路由失败；已关闭通道卡死单对端主动同步游标或误封诚实对端，导致后续新建通道无法同步；短时 CKB RPC 故障导致通道公告永久丢失或误封对端。
- **能测到什么**：在标准 CKB `v0.210.0` Devnet 与真实未修改 FNN 下，通过 `CkbRpcProxy` 无侵入记录转发的 CKB JSON-RPC 请求及注入短时方法级错误，黑盒验证 CKB/xUDT 存活通道零 `get_transaction` 与多跳付款守恒、已关闭通道旧路径回退与游标推进，以及瞬态 `get_live_cell` 故障延后恢复。
- **测不到的**：
  - 连接 `< v0.208.0`（缺失 `block_hash`）旧版 CKB 的降级/升级切换：仓库标准 `download.py` 仅维护 CKB `v0.210.0`，且长时延后场景受已跟踪上游缺陷 [nervosnetwork/fiber#1860](https://github.com/nervosnetwork/fiber/issues/1860) 影响。
  - 伪造签名消息、畸形 `get_live_cell` 响应（缺 `cell`/`data`）、`get_header` 返回 `None`、以及被动同步二轮补检的单 tick 竞态：需内部桩控制响应或在未修改节点上无法稳定构造，归属上游 Rust 单元测试与已有问题单 [nervosnetwork/fiber#1859](https://github.com/nervosnetwork/fiber/issues/1859)。

依据：[nervosnetwork/fiber#1842](https://github.com/nervosnetwork/fiber/pull/1842)（关联 [nervosnetwork/ckb#5269](https://github.com/nervosnetwork/ckb/pull/5269)），验收基线 `fnn Fiber v0.11.0-rc3 (6867d81)` + `ckb 0.210.0`。

## 需要你决定

无。

## 用例

公共约定：独立 `FiberTest`（真实 `ckb 0.210.0` Devnet + `CURRENT_DEV` release `fnn`），被测观测节点通过本地 `CkbRpcProxy` 访问 CKB RPC；金额单位 Shannon（`1 CKB = 100_000_000 Shannon`）；`created_timestamp` 独立对照 CKB `get_header(block_hash)` 的区块时间戳，付款后独立核对多跳各端通道余额守恒。单条用例耗时约 35–75 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `GCA-01` | - [x] CKB Devnet 下启动 A、B、C（C 经 `CkbRpcProxy`），按 `A - B - C` 开通公开 CKB 通道 A-B 与 B-C；再启动仅连 C 的 D（经 `CkbRpcProxy`）完成单对端主动同步，并由 C 经 B 向 A 发起 10 CKB 多跳付款（约 45–60s） | C 与 D 均收录 A-B/B-C，A-B 的 `capacity` 等于双端可用余额且不超过链上资金 cell 容量、`created_timestamp` 精确等于链上区块头时间戳、D `synced_to_graph` 为 `true`；C 与 D 代理均对 A-B 资金 cell 发起 `get_live_cell(with_data=true)` 且对 A-B 资金交易的 `get_transaction` 次数均为 0；C→B→A 多跳付款成功且各端余额与转发费守恒 | 存活 CKB 通道公告退化调用 `get_transaction`、字段或时间戳解析错误，或破坏多跳付款路由 | P0 |
| `GCA-02` | - [x] 发行 xUDT 并为 A、B 充值后，启动 A、B、C（C 经 `CkbRpcProxy`），按 `A - B - C` 开通公开 xUDT 通道 A-B 与 B-C；再启动仅连 C 的 D（经 `CkbRpcProxy`）完成单对端主动同步，并由 C 经 B 向 A 发起多跳 xUDT 付款（约 50–70s） | C 与 D 均收录 A-B/B-C，A-B 的 `capacity` 精确等于链上资金 cell data 前 16 字节小端 UDT 数量、`udt_type_script` 一致、`created_timestamp` 精确等于区块头时间戳、D `synced_to_graph` 为 `true`；C 与 D 代理均调用 `get_live_cell(with_data=true)` 且对 A-B 资金交易的 `get_transaction` 次数均为 0；多跳 xUDT 付款成功且三端 UDT 余额与转发费守恒 | `get_live_cell` 输出数据解包异常导致 xUDT 通道校验失败、容量错算或无法路由 | P0 |
| `GCA-03` | - [x] A 与 B 开通公开 CKB 通道 Ch1 并在双端入图后协作关闭且出块确认其资金 cell 变为 `unknown`（已花费），随后 A 与 B 再开通新公开 CKB 通道 Ch2；启动仅连 B 的 D（经 `CkbRpcProxy`）触发单对端主动同步（约 55–75s） | D 对已花费 Ch1 调用 `get_live_cell` 返回 `unknown` 后回退调用 `get_transaction` 获取建链历史并静默丢弃 Ch1，不误封或断开 B；主动同步游标继续推进并收录 Ch2（对 Ch2 资金交易 `get_transaction` 次数为 0），最终 D 仅保留 Ch2 且 `synced_to_graph` 为 `true` | 已关闭通道的公告阻断主动同步游标推进、漏同步后续活跃通道或误封诚实对端 | P0 |
| `GCA-05` | - [x] 启动经 `CkbRpcProxy` 连接 CKB 的被动观测节点 C 并连接 B，待 C 初始同步就绪后由代理拦截 `get_live_cell` 返回 JSON-RPC 错误；期间 A 与 B 开通公开 CKB 通道 Ch1 并在双端入图，保持故障约 3 秒后解除拦截（约 40–60s） | 故障期间 C 延后校验不收录 Ch1 且保持与 B 正常连接（不断连、不误封）；解除拦截后 C 在有界时间内通过 `get_live_cell(with_data=true)` 自动补齐收录 Ch1、`created_timestamp` 精确等于链上区块头时间戳，对 Ch1 资金交易的 `get_transaction` 次数为 0 且持续与 B 保持连接 | 短时瞬态 CKB RPC 错误导致通道公告永久丢失或误封诚实广播对端 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 远端公开通道公告校验路径
  - 存活 CKB 通道的被动广播与单对端主动同步走 `get_live_cell` 零 `get_transaction` 并支持多跳付款：`GCA-01` [primary] -> `SPEC-01`
  - 存活 xUDT 通道的被动广播与单对端主动同步走 `get_live_cell` 零 `get_transaction` 并支持多跳付款：`GCA-02` [primary] -> `SPEC-01`
  - [not_applicable] — 不符合黑盒用例偏好：畸形 `get_live_cell` 响应（缺 `cell`/`data`）与非零输出索引边界由上游 Rust 单元测试覆盖（`crates/fiber-lib/src/fiber/tests/gossip.rs`）
- 非存活通道公告回退路径
  - 已花费通道单对端主动同步回退 `get_transaction`、无惩罚丢弃并继续收录后续存活通道：`GCA-03` [primary] -> `SPEC-02`
  - [not_applicable] — 不符合黑盒用例偏好：未上链伪造交易与单批缓存复用由上游 Rust 单元测试覆盖
- 瞬态 CKB RPC 故障延后与恢复
  - 短时 `get_live_cell` 错误期间延后不误封，恢复后零 `get_transaction` 自动收录：`GCA-05` [primary] -> `SPEC-03`
  - [not_applicable] — 不符合黑盒用例偏好：`< v0.208.0` 低版本 CKB 降级升级不在仓库标准 `download.py` 版本矩阵内且受 [nervosnetwork/fiber#1860](https://github.com/nervosnetwork/fiber/issues/1860) 跟踪；`get_header` 返回 `None` 与 `recheck_complete` 单 tick 竞态归属上游 Rust 单元测试与 [nervosnetwork/fiber#1859](https://github.com/nervosnetwork/fiber/issues/1859)
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：存活公开通道公告通过 `get_live_cell` 区块哈希完成校验且不调用 `get_transaction`
- Condition: CKB 节点版本 `>= v0.209.0`（`get_live_cell` 返回 `block_hash`），远端节点间开通公开 CKB 或 xUDT 通道并广播公告，观测节点经被动广播或单对端主动同步接收该公告。
- Expected: 观测节点通过 `get_live_cell(with_data=true)` 与 `get_header(block_hash)` 完成通道公告校验与入图，不对远端资金交易调用 `get_transaction`；图视图中的容量、UDT 脚本与 `created_timestamp` 与链上真值一致，且据此构建的多跳付款成功并保持余额守恒。
- Observable: `CkbRpcProxy.recorded_requests` 中的 `get_live_cell` 与 `get_transaction` 记录、`graph_channels`、`node_info.synced_to_graph`、链上 `get_live_cell`/`get_header` 真值、付款终态及各跳 `list_channels` 余额变化。
- Basis: [nervosnetwork/fiber#1842](https://github.com/nervosnetwork/fiber/pull/1842) 存活资金 cell 快速校验路径。
- Source: explicit
- Testing: required

### SPEC-02：已花费公开通道公告在主动同步中回退 `get_transaction` 且不阻断游标推进
- Condition: 公开通道 Ch1 已上链关闭花费（链上 `get_live_cell` 返回 `unknown`），随后建立新公开通道 Ch2；新节点仅连接持有两段历史 gossip 的单一对端发起主动同步。
- Expected: 新节点对 Ch1 的 `get_live_cell` 返回非存活状态后回退调用 `get_transaction` 校验历史并静默丢弃 Ch1，不断开或封禁对端，游标继续推进并经 `get_live_cell` 零 `get_transaction` 收录 Ch2 且完成初始图同步。
- Observable: `CkbRpcProxy.recorded_requests` 对 Ch1/Ch2 的 `get_live_cell` 与 `get_transaction` 调用记录、`list_peers`、`graph_channels` 与 `node_info.synced_to_graph`。
- Basis: [nervosnetwork/fiber#1842](https://github.com/nervosnetwork/fiber/pull/1842) 非存活资金 cell 保留 `get_transaction` 游标回退路径。
- Source: explicit
- Testing: required

### SPEC-03：瞬态 `get_live_cell` RPC 错误触发延后校验且恢复后自动收敛
- Condition: 被动观测节点同步就绪后，本地 `CkbRpcProxy` 短时（约 3 秒）拦截 `get_live_cell` 返回 JSON-RPC 错误；期间远端开通新公开通道，随后代理恢复转发。
- Expected: 故障期间节点延后校验、不提前收录该通道、不断开或封禁广播对端；解除故障后节点自动通过 `get_live_cell(with_data=true)` 收录通道且不调用 `get_transaction`，`created_timestamp` 与链上区块头一致。
- Observable: 故障窗口期与恢复后 `graph_channels`、`list_peers`、`CkbRpcProxy.recorded_requests` 与链上区块头时间戳。
- Basis: [nervosnetwork/fiber#1842](https://github.com/nervosnetwork/fiber/pull/1842) 延后校验恢复路径。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：
  - `created_timestamp` 直接由 CKB RPC `get_live_cell` 返回的 `block_hash` 查 `get_header` 独立计算；
  - CKB 通道容量核对双端 `list_channels` 可用余额之和且 `<=` 链上资金 cell 容量；xUDT 通道容量独立解包链上资金 cell `data.content` 前 16 字节小端整数；
  - 多跳付款依据转发费公式 `(amount * fee_rate + 999_999) // 1_000_000` 独立核对付款方、中继方与收款方通道余额变化；
  - RPC 调用路径由进程外透明 `CkbRpcProxy` 独立观测，远端观测节点不持有 A-B 资金交易，排除本地钱包交易干扰。
- **实际入口与观察**：全部经真实未修改 `CURRENT_DEV` release `fnn`、真实 `ckb 0.210.0` Devnet、公开 JSON-RPC 与 `CkbRpcProxy` 驱动。
- **证明边界**：真实节点黑盒验证存活 CKB/UDT 零 `get_transaction` 快速路径、已花费通道回退与瞬态错误自愈；单 tick 竞态与畸形 RPC 响应由上游 `crates/fiber-lib/src/fiber/tests/gossip.rs` 单元测试覆盖。
