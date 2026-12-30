# 通道参数边界校验与 `update_channel` 原子性

## 导读

- **这个改动要做什么**：在通道开通、接受和更新接口上统一执行合理的费率上限校验，同时确保 `update_channel` 在部分参数不合法时整次调用原子失败，不会提前修改并持久化通道的启用状态。
- **行为变化**：
  - 改动前，`open_channel` 未对 `commitment_fee_rate` 设置独立上限（仅受预留容量间接约束），`open_channel` / `accept_channel` / `update_channel` 允许传入超过 `u64::MAX` 的 `tlc_fee_proportional_millionths`；`update_channel` 同时传入 `enabled: false` 与其他非法参数时可能发生部分状态改写。
  - 改动后，`commitment_fee_rate` 上限统一为 `100_000`（`100_000` 放行并可正常建通道与强关，`100_001` 直接拒绝）；`tlc_fee_proportional_millionths` 上限统一为 `u64::MAX`（`0xffffffffffffffff` 放行，`u64::MAX + 1` 在开通、接受、更新三个入口均被拒绝）；`update_channel` 遇到非法参数时整体拒绝，`enabled` 保持原值不变且不影响通道继续付款。
  - 适用于包含 [nervosnetwork/fiber#1832](https://github.com/nervosnetwork/fiber/pull/1832) 的 FNN（`v0.11.0-rc3` 及之后版本）。
- **最怕出什么问题**：超过 `100_000` 的承诺费率仍被接受或合法上限 `100_000` 被误拒；`u64::MAX + 1` 在任一通道 RPC 入口漏检或 `u64::MAX` 被误拒；失败的 `update_channel` 调用把 `enabled` 半途改成 `false` 导致通道静默停用。
- **能测到什么**：在真实 `ckb 0.210.0` Devnet 与真实未修改 `CURRENT_DEV` release `fnn` 下，通过公开 RPC `open_channel`、`accept_channel`、`update_channel`、`list_channels`、`graph_channels` 及真实链下付款，双端验证 `commitment_fee_rate` 上限、`tlc_fee_proportional_millionths` 三入口边界，以及 `update_channel` 失败时的原子性。
- **测不到的**：
  - `open_channel_with_external_funding` 内部参数复用路径、协作关闭超大对端 `close_script` 费用预留校验、崩溃重启重放清理、重连线序与在线等待累加、强关排除 TLC 链上对账：需外部构造帧、特定崩溃点或内部状态机控制，已由上游 Rust 单元测试覆盖（`crates/fiber-lib/src/fiber/fee.rs`、`crates/fiber-lib/src/fiber/channel.rs`、`crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs`）。

依据：[nervosnetwork/fiber#1832](https://github.com/nervosnetwork/fiber/pull/1832)，验收基线 `fnn Fiber v0.11.0-rc3 (6867d81)` + `ckb 0.210.0`。

## 需要你决定

无。

## 用例

公共约定：真实 `ckb 0.210.0` Devnet + `CURRENT_DEV` release `fnn`；金额单位 Shannon（`1 CKB = 100_000_000 Shannon`）；涉及双端状态时分别独立查询发起方与接收方 `list_channels` / `graph_channels`。单条用例耗时约 25–55 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `CHLC-01` | - [x] 使用 `commitment_fee_rate = 100_001`（上限 + 1）调用 `open_channel`；随后改用 `commitment_fee_rate = 100_000`（上限）调用 `open_channel` 并等待双端建通道就绪（约 25–40s） | `100_001` 被拒绝且报错包含 `greater than the maximum 100000`，双端 `list_channels(include_closed=true)` 均无残留通道；`100_000` 放行，双端均进入 `ChannelReady` 且可正常完成付款 | 超限承诺费率被接受导致后续无法协作关闭，或合法上限 `100_000` 被误拒 | P0 |
| `CHLC-02` | - [x] 依次在 `open_channel`、`accept_channel` 与 `update_channel` 传入 `tlc_fee_proportional_millionths = u64::MAX + 1`（`0x10000000000000000`）与 `u64::MAX`（`0xffffffffffffffff`）（约 35–55s） | 三个入口对 `u64::MAX + 1` 均返回超限参数错误且不产生异常通道或销毁待接受 offer；对 `u64::MAX` 均放行，通道双端进入 `ChannelReady`，本地 `list_channels` 与双端 `graph_channels` 均精确反映 `0xffffffffffffffff` | 超出 `u64::MAX` 的转发费率绕过任一通道入口导致后续截断或溢出 | P0 |
| `CHLC-03` | - [x] 对处于 `ChannelReady` 且 `enabled=true` 的公开通道调用 `update_channel`，分别同时传入 `enabled=false` + 非法 `tlc_expiry_delta=0x1`，以及 `enabled=false` + 非法 `tlc_fee_proportional_millionths=u64::MAX+1`；随后发起真实付款验证通道仍可用（约 25–40s） | 两次 `update_channel` 均返回参数错误；双端 `list_channels` 与 `graph_channels` 中该通道 `enabled` 均保持 `true`、原有费率与 `tlc_expiry_delta` 不变；随后经该通道发起的真实付款成功且余额守恒 | 失败的 `update_channel` 半途改写并持久化 `enabled=false` 导致通道被静默禁用 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 通道开通承诺费率上限校验
  - `open_channel` 拒绝 `100_001` 且不建挂起通道，放行 `100_000` 并双端就绪：`CHLC-01` [primary] -> `SPEC-01`
- 通道转发费率 `u64::MAX` 上限校验
  - `open_channel`、`accept_channel`、`update_channel` 统一拒绝 `u64::MAX + 1`、放行 `u64::MAX`：`CHLC-02` [primary] -> `SPEC-02`
  - [not_applicable] — 不符合黑盒用例偏好：`open_channel_with_external_funding` 复用同一校验函数，已由上游 Rust 单元测试覆盖
- `update_channel` 失败原子性
  - 同时传 `enabled=false` 与非法 `tlc_expiry_delta` 或超限费率时整体拒绝，不部分改写 `enabled`：`CHLC-03` [primary] -> `SPEC-03`
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：`commitment_fee_rate` 上限为 `100_000`
- Condition: 调用 `open_channel` 时分别传入 `commitment_fee_rate = 100_001` 与 `100_000`（资金与预留满足要求）。
- Expected: `100_001` 被参数校验拒绝且不在双端留下通道或待接受记录；`100_000` 被接受并可完成双端开通与支付。
- Observable: `open_channel` RPC 返回/错误信息，双端 `list_channels` 状态与付款结果。
- Basis: [nervosnetwork/fiber#1832](https://github.com/nervosnetwork/fiber/pull/1832) `crates/fiber-lib/src/fiber/fee.rs` `MAX_COMMITMENT_FEE_RATE = DEFAULT_COMMITMENT_FEE_RATE * 100`。
- Source: explicit
- Testing: required

### SPEC-02：`tlc_fee_proportional_millionths` 在开通、接受、更新三入口均以 `u64::MAX` 为上限
- Condition: 对 `open_channel`、`accept_channel` 与 `update_channel` 分别传入 `u64::MAX + 1`（`0x10000000000000000`）与 `u64::MAX`（`0xffffffffffffffff`）。
- Expected: `u64::MAX + 1` 在三个入口均返回参数错误且不破坏已有通道或待接受 offer；`u64::MAX` 在三个入口均被接受，双端 `list_channels` 与 `graph_channels` 精确保存 `0xffffffffffffffff`。
- Observable: 三个 RPC 返回/错误信息，双端 `list_channels`（含 `only_pending=true`）与 `graph_channels` 字段值。
- Basis: [nervosnetwork/fiber#1832](https://github.com/nervosnetwork/fiber/pull/1832) `crates/fiber-lib/src/fiber/fee.rs` 与 `crates/fiber-lib/src/rpc/channel.rs`。
- Source: explicit
- Testing: required

### SPEC-03：`update_channel` 参数校验失败保持原子性，不部分修改 `enabled`
- Condition: 公开通道已处于 `ChannelReady` 且 `enabled == true`，调用方在一次 `update_channel` 请求中同时传入 `enabled: false` 与非法 `tlc_expiry_delta`（或超限 `tlc_fee_proportional_millionths`）。
- Expected: RPC 返回错误；本端 `list_channels` 与双端 `graph_channels` 中 `enabled` 保持 `true`，原有通道参数未变更，且通道仍可正常完成付款。
- Observable: `update_channel` 错误响应、双端 `list_channels` 与 `graph_channels` 的 `enabled`/费率字段，以及后续付款终态与双端余额变化。
- Basis: [nervosnetwork/fiber#1832](https://github.com/nervosnetwork/fiber/pull/1832) `crates/fiber-lib/src/fiber/channel.rs` 更新参数先验校验逻辑。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：
  - 协议常量 `MAX_COMMITMENT_FEE_RATE = 100_000`、`MAX_TLC_FEE_PROPORTIONAL_MILLIONTHS = 2^64 - 1` 独立构造 `max` 与 `max + 1` 精确边界；
  - 失败调用除断言异常外，独立核查双端 `list_channels` / `only_pending` 无脏状态、`enabled` 与原费率未被部分改写；
  - 正向调用独立在双端验证 `ChannelReady`、`graph_channels` 费率与真实链下付款余额守恒。
- **实际入口与观察**：全部通过真实未修改 `CURRENT_DEV` release `fnn` + `ckb 0.210.0` Devnet 的公开 JSON-RPC 驱动，同时同步修正原 `open_channel` 用例中早于 `#1832` 的超限常量（`commitment_fee_rate = 21978021` 与 `tlc_fee_proportional_millionths = u128::MAX`）。
- **证明边界**：真实节点黑盒验证公开 RPC 边界、状态隔离与原子性；外部资助与内部帧/链上对账逻辑由上游 Rust 单元测试覆盖。
