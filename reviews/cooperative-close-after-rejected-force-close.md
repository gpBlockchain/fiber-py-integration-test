# 强关遭交易池冲突拒绝后协商关闭确认的通道收口

来源：回归验证 [nervosnetwork/fiber#1902](https://github.com/nervosnetwork/fiber/issues/1902)（`v0.11.0-rc2` 在本地强关承诺交易遭 `PoolRejectedRBF` 拒绝且 tracer 终态 `Rejected` 后，原协商关闭交易上链确认，通道仍永久卡在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`），并对照 Fiber `develop`（PR #1832 + PR #1846）验证收敛行为与双端守恒。

## 导读

- **要回答的问题**：当 V2 CKB 通道的协商关闭交易已进入 CKB 交易池但尚未确认，一侧（尤其是缺少活跃协商关闭 tracer 的 acceptor 或 initiator）触发本地强关并遭 CKB 以 `PoolRejectedRBF`（`-1111`）拒绝、且强关交易 tracer 已达到终态 `Rejected` 后，原协商关闭交易随后上链确认时，双端是否都能在有界时间内收敛为 `Closed / COOPERATIVE` 且 `shutdown_transaction_hash` 精确指向协商关闭交易。
- **外部可见行为变化**：在 `v0.11.0-rc2`（`b6f722f`）上，`handle_remote_channel_shutdown` 仅识别对端单输出承诺锁强关交易，忽略协商关闭交易，导致无活跃协商 tracer 的一侧在 `CheckChannelsShutdown` 周期巡检与重启后均永久卡死在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`、`shutdown_transaction_hash: null`；在包含 PR #1832 的 `develop` 上，`handle_remote_channel_shutdown` 通过 `matches_cooperative_close_tx` 识别已确认的协商关闭交易并完成 `Closed / COOPERATIVE` 收口。
- **主要风险**：
  1. 强关交易被拒且 tracer 退出后，通道失去本地追踪，协商关闭确认后永久停留在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`；
  2. 仅因强关交易 `Rejected` 就误将通道判为 `Closed`（协商交易尚未上链）；
  3. 活跃协商 tracer 与被拒强关并存时，`ClosingTransactionFailed` 误伤正常协商收口；
  4. 收口后余额/手续费不守恒、残留 TLC 或重启后状态回退。
- **范围与未测边界**：覆盖 V2 原生 CKB 通道（含已结清付款后的双边非零余额拆分）在 `release` 构型 `fnn`（`CHECK_CHANNELS_INTERVAL = 60s`、`CHECK_CHANNELS_SHUTDOWN_INTERVAL = 300s`）下的 acceptor 侧、initiator 侧以及原地不重启竞态三类黑盒回归。不依赖测试钩子、不修改被测二进制、不依赖 `Cell Dep` 解析失败、不依赖无公开屏障的亚毫秒级 P2P 竞态。
- **「重启清 tracer」与现场未重启路径对照**：在 `fiber#1902` 现场日志中节点未见重启——acceptor 在 `ShutdownV2` 阶段因 `Cannot resolve cell dep for type id` 导致 `build_shutdown_tx` 首次失败，对端早到的 `ClosingSignedV2` 被 `V2 closing before fixed transaction` 拒绝，使 `ClosingSessionV2.remote_response` 保持 `None`、本端从未创建协商关闭 tracer，30 秒后不活跃超时触发本地强关（设置 `superseded_by_force_close = true`）。本套回归通过「协商关闭入池后停对端并重启本端再调用 `shutdown_channel(force=true)`」确定性复现「无内存协商 tracer + `superseded_by_force_close = true` + 保留 `ClosingSessionV2.transaction`」状态，唯一持久化字段差异为 `remote_response`（现场为 `None`，重启清 tracer 为 `Some(...)`）；经 `develop` 源码核查，在 `superseded_by_force_close = true` 后 `progress_close_v2`、`is_waiting_local_force_close_confirmation` 与 `matches_cooperative_close_tx` 均不再依赖 `remote_response`，两条路径对账行为完全等价。

## 需要你决定

无。预期行为来自 [nervosnetwork/fiber#1902](https://github.com/nervosnetwork/fiber/issues/1902) 明确契约及 Fiber 通道关闭语义。

## 用例

### 公共前提与观测口径

- **拓扑与通道配置**：直连双节点 V2 CKB 通道 `initiator (fiber1) <-> acceptor (fiber2)`，开通道 `funding_amount = 1000 CKB + DEFAULT_MIN_DEPOSIT_CKB`，`commitment_fee_rate = 1000` shannons/KB（低于协商关闭 `fee_rate = 3000` shannons/KB，保证本地承诺交易与池中协商关闭交易竞争同一 `funding outpoint` 时触发真实 CKB `PoolRejectedRBF`）。开通道后先完成一笔 `200 CKB` 付款，使双端均为非零余额且 `commitment_number > 0`。
- **只读代理观测**：双节点均经各自只读 `CkbRpcProxy` 连接 CKB，不注入伪造错误，仅记录真实转发的 `send_transaction` 请求与 CKB 上游 JSON-RPC 响应，用于确证本地强关提交消费同一 `funding outpoint`、为单输出承诺交易且收到真实 `-1111`（`PoolRejectedRBF`）错误。
- **终态 `Rejected` 与 `pending` 分离**：协商关闭前调用 `stop_miner()` 暂停出块，使协商关闭交易停留在 CKB 交易池 `pending`；强关收到 `PoolRejectedRBF` 后，通过清空 `proposals` 与 `transactions` 连续出 5 个空块（跨过 `CKB_TX_TRACING_CONFIRMATIONS = 4`），使强关 tracer 达到终态 `Rejected` 并记录 `ClosingTransactionFailed`，同时全程校验协商关闭交易仍为 `pending`，据此独立验证「`Rejected` 本身不判 `Closed`」。
- **等待预算**：Fiber `crates/fiber-lib/src/fiber/network.rs` 中 `CHECK_CHANNELS_SHUTDOWN_INTERVAL` 编译期写死为 `300s`（5 分钟），且节点启动时与收到 `ClosingTransactionFailed` 后均不会立即触发 `CheckChannelsShutdown`；因此无活跃协商 tracer 的一侧必须等待至多一个完整的 `300s` 周期才能由 `CheckChannelsShutdown -> handle_remote_channel_shutdown -> matches_cooperative_close_tx` 完成对账，收敛轮询上限设为 `360s`。`COOP-CLOSE-RACE-01` 与 `COOP-CLOSE-RACE-02` 单条耗时约 5.5～6.5 分钟，`COOP-CLOSE-RACE-03`（活跃协商 tracer 仍在）约 0.5～1 分钟。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `COOP-CLOSE-RACE-01` | - [x] V2 CKB 通道完成一笔 200 CKB 付款后暂停出块，initiator 以 3000 费率发起协商关闭并使协商交易停留在池中；停 initiator 并重启 acceptor 清除其内存协商 tracer，随后 acceptor 调 `shutdown_channel(force=true)`（commitment 费率 1000）触发真实 `PoolRejectedRBF`，连续出 5 个空块使强关 tracer 终态 `Rejected` 且协商交易仍 `pending`；随后重启 initiator 并恢复出块确认协商关闭交易，确认后再重启 acceptor 复查（约 5.5～6.5 分钟，含编译期 300s `CheckChannelsShutdown` 周期） | 强关阶段代理观测到真实 `-1111`/`PoolRejectedRBF`，出 5 个空块后强关达到终态 `Rejected` 且此时 acceptor 仍为 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`、`shutdown_transaction_hash` 为空；协商关闭确认后 360 秒内，双端均收敛为 `Closed / COOPERATIVE`、`shutdown_transaction_hash == coop_close_tx_hash`、无残留 TLC，链上输出与双端钱包净增量及手续费严格等于 funding 容量；再次重启 acceptor 后双端仍保持 `Closed / COOPERATIVE` 不回退 | 对应 #1902 主场景：acceptor 强关被拒且无活跃协商 tracer 时，协商关闭确认后永久卡在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION` 或误因 `Rejected` 提前关闭 | P0 |
| `COOP-CLOSE-RACE-02` | - [x] V2 CKB 通道完成一笔 200 CKB 付款后暂停出块，initiator 以 3000 费率发起协商关闭并使协商交易停留在池中；停 acceptor 并重启 initiator 清除其内存协商 tracer，随后 initiator 调 `shutdown_channel(force=true)` 触发真实 `PoolRejectedRBF`，出 5 个空块使强关 tracer 终态 `Rejected` 且协商交易仍 `pending`；随后重启 acceptor 并恢复出块确认协商关闭交易，确认后再重启 initiator 复查（约 5.5～6.5 分钟，含编译期 300s `CheckChannelsShutdown` 周期） | 强关阶段代理观测到真实 `-1111`/`PoolRejectedRBF`，出 5 个空块后强关达到终态 `Rejected` 且此时 initiator 仍为 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`、`shutdown_transaction_hash` 为空；协商关闭确认后 360 秒内，双端均收敛为 `Closed / COOPERATIVE`、`shutdown_transaction_hash == coop_close_tx_hash`、无残留 TLC，链上输出与双端钱包净增量及手续费严格守恒；再次重启 initiator 后状态不回退 | initiator 侧在同等竞态顺序下未走通 `matches_cooperative_close_tx` 对账或角色不对称导致卡死 | P1 |
| `COOP-CLOSE-RACE-03` | - [x] V2 CKB 通道完成一笔 200 CKB 付款后暂停出块，initiator 以 3000 费率发起协商关闭并使协商交易停留在池中；双端均不重启，acceptor 在活跃协商 tracer 仍存活时立即调 `shutdown_channel(force=true)` 触发真实 `PoolRejectedRBF`，出 5 个空块使强关 tracer 终态 `Rejected` 且协商交易仍 `pending`；随后恢复出块确认协商关闭交易（约 0.5～1 分钟） | 强关阶段代理观测到真实 `-1111`/`PoolRejectedRBF`，出 5 个空块后强关达到终态 `Rejected` 且此时 acceptor 仍为 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`、`shutdown_transaction_hash` 为空；协商关闭确认后 360 秒内，双端均收敛为 `Closed / COOPERATIVE`、`shutdown_transaction_hash == coop_close_tx_hash`、无残留 TLC，链上输出与双端钱包净增量及手续费严格守恒 | 原地竞态中强关的 `ClosingTransactionFailed` 事件误清理或破坏同通道活跃协商关闭收口 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 协商关闭交易在池中未确认期间，一侧触发本地强关遭 `PoolRejectedRBF` 拒绝且 tracer 终态 `Rejected`，随后协商关闭交易上链确认
  - 无活跃协商 tracer（依赖周期对账识别已确认协商关闭交易）
    - acceptor 侧触发被拒强关并覆盖确认后重启持久化：COOP-CLOSE-RACE-01 [primary] -> SPEC-01, SPEC-02, SPEC-03, SPEC-04
    - initiator 侧对称触发被拒强关并覆盖确认后重启持久化：COOP-CLOSE-RACE-02 [primary] -> SPEC-01, SPEC-02, SPEC-03, SPEC-04
    - 不借助重启、仅靠单向截断对端 `ClosingSignedV2` 触发 30 秒不活跃超时自动强关：[not_applicable] — 无公开收发屏障稳定制造单向 `ClosingSignedV2` 丢失（不违背禁止脆弱 P2P 时序竞态原则）；超时路径与公开 `shutdown_channel(force=true)` 共用 `handle_shutdown_command(force=true)` 并落入同一 `ClosingSessionV2.superseded_by_force_close=true` 状态，已由 acceptor 侧主用例等价覆盖，且上游 Fiber 内部已具备超时强关与 `ClosingSessionV2` 单元测试
    - 旧版 `v0.11.0-rc2` 已卡死数据目录直接升级至 `develop` 自动恢复：[not_applicable] — 长期回归套件仅使用仓库默认 `FiberConfigPath.CURRENT_DEV` 二进制，不在常规 CI 中内置历史预发布 tag 二进制；跨版本升级恢复已在本次多版本验证报告中独立实测并留档
  - 活跃协商 tracer 仍存活（原地不重启竞态）
    - acceptor 侧原地强关被拒后不干扰活跃协商收口：COOP-CLOSE-RACE-03 [primary] -> SPEC-01, SPEC-02, SPEC-03
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：本地强关遭池冲突拒绝且终态 `Rejected` 本身不得误判关闭
- Condition: 协商关闭交易已进入 CKB 交易池 `pending` 且尚未上链；本侧本地承诺交易（费率低于协商关闭交易）广播时收到真实 CKB `-1111`（`PoolRejectedRBF`），并在连续出空块跨过确认阈值（4 块）后使强关 tracer 达到终态 `Rejected`。
- Expected: 在协商关闭交易确认之前，仅因强关交易 `Rejected` 不得将通道标记为 `Closed`，通道保持 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION` 且 `shutdown_transaction_hash` 为 `null`。
- Observable: `CkbRpcProxy` 记录到针对同一 `funding outpoint` 单输出承诺交易的 `-1111`/`PoolRejectedRBF` 响应、CKB `get_transaction` 返回该强关交易 `rejected` 且协商交易仍为 `pending`、节点日志出现 `ClosingTransactionFailed`、`list_channels(include_closed=true)` 仍为 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`。
- Basis: [nervosnetwork/fiber#1902](https://github.com/nervosnetwork/fiber/issues/1902) 明确要求「Rejection alone should not be treated as proof of closure」。
- Source: explicit
- Testing: required

### SPEC-02：协商关闭交易确认后在有界时间内双端收敛为协商 `Closed`
- Condition: 在满足 SPEC-01 后，原协商关闭交易上链并达到确认阈值（>= 4 块），无论本侧是否仍持有内存协商 tracer（含 acceptor 与 initiator 两种角色及原地不重启竞态）。
- Expected: 在有界窗口（覆盖编译期 `300s` `CHECK_CHANNELS_SHUTDOWN_INTERVAL`，上限 `360s`）内，双端均收敛为 `Closed / COOPERATIVE`、`shutdown_transaction_hash == coop_close_tx_hash`、无残留 TLC（`pending_tlcs == []`、`offered_tlc_balance == "0x0"`、`received_tlc_balance == "0x0"`）。
- Observable: 双端 `list_channels(include_closed=true)` 返回的状态、标志、`shutdown_transaction_hash` 与 TLC 字段。
- Basis: [nervosnetwork/fiber#1902](https://github.com/nervosnetwork/fiber/issues/1902) 及 Fiber PR #1832（`matches_cooperative_close_tx`）。
- Source: explicit
- Testing: required

### SPEC-03：协商关闭链上输出与双端钱包余额严格守恒
- Condition: 通道开立后完成一笔直连付款使双方均持有非零余额，随后协商关闭交易上链确认。
- Expected: 协商关闭交易消费原 `funding outpoint`，两个输出锁脚本与双方关闭脚本匹配，`initiator_output + acceptor_output + fee == funding_capacity`（`fee > 0`），且双端 CKB 链上钱包容量净增量分别严格等于对应输出金额（精确到 1 Shannon）。
- Observable: CKB `get_transaction` 对 funding 与协商关闭交易的输出解析，以及关闭前后双方 `get_cells_capacity` 差值。
- Basis: `AGENTS.md` 双端验证与资金守恒约束及 [nervosnetwork/fiber#1902](https://github.com/nervosnetwork/fiber/issues/1902) 资金核对口径。
- Source: explicit
- Testing: required

### SPEC-04：收敛后的协商 `Closed` 状态在重启后保持稳定
- Condition: 通道按 SPEC-02 收敛为 `Closed / COOPERATIVE` 后，重启曾触发被拒强关的一侧节点。
- Expected: 重启后双端查询 `list_channels(include_closed=true)` 仍保持 `Closed / COOPERATIVE` 且 `shutdown_transaction_hash == coop_close_tx_hash`，不回退至 `ShuttingDown` 或丢失关闭交易哈希。
- Observable: 重启前后双端 `list_channels(include_closed=true)` 响应。
- Basis: 防止 `ClosingSessionV2.superseded_by_force_close=true` 持久化记录在重启恢复阶段干扰已关闭通道状态。
- Source: explicit
- Testing: required

## 验证设计

- **自动化映射**：`test_cases/fiber/devnet/shutdown_channel/test_cooperative_close_after_rejected_force_close.py`
  - `COOP-CLOSE-RACE-01` → `TestCooperativeCloseAfterRejectedForceClose::test_acceptor_reconciles_cooperative_close_after_rejected_force_close`
  - `COOP-CLOSE-RACE-02` → `TestCooperativeCloseAfterRejectedForceClose::test_initiator_reconciles_cooperative_close_after_rejected_force_close`
  - `COOP-CLOSE-RACE-03` → `TestCooperativeCloseAfterRejectedForceClose::test_in_place_rejected_force_close_does_not_block_cooperative_close`
- **避免假通过**：不通过代理注入伪造的 `-1111`；必须由真实 CKB 交易池因费率更低且输入冲突返回真实 `PoolRejectedRBF`；必须先通过空块确认推进使强关 tracer 终态 `Rejected` 且在协商交易仍为 `pending` 时断言未提前 `Closed`，再恢复出块确认协商关闭交易；必须分别独立断言双端状态与精确到 1 Shannon 的链上余额守恒。
- **上游内部单测覆盖核查（AGENTS.md 集成无法覆盖项跟进）**：核查 `nervosnetwork/fiber` `origin/develop`（`1705ddcb`）内部单测，`channel_session.rs` 已覆盖 `peer_does_not_reply_ack_in_time()` 与 `superseded_by_force_close`（如 `test_v2_offline_restart_rearms_closing_signature_watchdog`），`network/tests.rs` 已覆盖 `is_waiting_local_force_close_confirmation`；但 `matches_cooperative_close_tx` 与 `handle_remote_channel_shutdown` 协商关闭对账分支目前尚无独立 Rust 单元测试（且 `ClosingTransactionFailed` 后不会立即触发 `check_channel_shutdown`，需等待编译期 300s `CHECK_CHANNELS_SHUTDOWN_INTERVAL`），已留档于测试报告供上游跟进。
