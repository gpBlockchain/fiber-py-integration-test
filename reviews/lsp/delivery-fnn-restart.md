# Hosted LSP 在途投递跨 FNN 重启恢复

## 导读

验证公共 Hosted LSP 节点（Public T）在持有进行中（`InFlight`）托管付款投递并扣住租户签名期间经历完整进程停机与重启后，仍保留原投递执行标识、上游 TLC 与租户驱逐保护，并在放行租户签名后单次完成端到端结算与四端余额守恒。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的托管投递持久化与重启恢复实现。测试基线为 `v0.11.0`，被测 FNN 为未修改的默认 devnet release 构建。

需要进程内 actor 钩子的受理一致性边界见 [delivery-acceptance-consistency.md](./delivery-acceptance-consistency.md)。

## 需要你决定

一条黑盒回归用例（`LSP-DELIVERY-07`）已映射到 [test_delivery_fnn_restart.py](../../test_cases/fiber/devnet/lsp/test_delivery_fnn_restart.py)。

## 用例

拓扑为 `P --(public 1000 CKB)--> T --(private 500 CKB)--> A`。通过公开 `send_payment`、`lsp_get_payment_delivery`、`lsp_evict_tenant`、`get_payment`、`get_invoice`、`get_channel_signing_status` 与双侧 `list_channels` 观察，单条耗时约 45–90 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-DELIVERY-07` | - [x] 发起真实 P→T→A 付款并在 A 的 `CompleteReceivedCommitment` 扣住签名使投递处于 `InFlight`；记录 `lsp_get_payment_delivery`、上游 P–T TLC 及待投递驱逐拒绝后，完整停止并重启未修改的 Public T 进程，待通道恢复 `ChannelReady` 后复核状态并放行 A 的签名 | 重启后 `lsp_get_payment_delivery` 保留完全一致的 `payment_hash`、`incoming_channel_id`、`incoming_tlc_id`、`tenant_id`、`private_channel_id`、`created_at`、`buffer_deadline`、`attempt_count` 与 `in_flight` 状态，上游 P–T TLC 保留且 `lsp_evict_tenant` 仍拒绝驱逐；放行签名后付款单次收敛为 `Success` / `Paid` / `succeeded`，四端余额精确守恒、无残留 TLC 且连续 5 秒稳定 | FNN 重启后托管投递记录丢失、身份错乱或重复下发导致资金异常 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 在途托管投递的完整重启恢复
  - 重启保留原 InFlight 投递身份并单次完成结算：LSP-DELIVERY-07 [primary] -> SPEC-01
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：完整 FNN 重启保留在途托管投递

- Condition: P→T→A 真实付款处于 `InFlight`（A 的外部签名尚未提交），公共节点 T 执行完整进程停机与重启。
- Expected: 重启后投递记录与上游 TLC 保持同一执行身份、不重复创建新投递，且租户在有在途投递时不可被驱逐；放行签名后单次完成结算并四端余额守恒。
- Observable: `lsp_get_payment_delivery`、`lsp_evict_tenant` 错误、四端 `list_channels`、`get_payment` 与 `get_invoice`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

## 验证设计

- **纯黑盒重启**：直接对未修改的 release `fnn` 执行 `fiber1.stop()` 与同目录 `fiber1.start()`，不依赖定制 `fnn` 二进制、进程内 actor 包装或 RocksDB 私有读取。
- **双端与四端守恒**：同时核对 P、T–P、T–A、A 四个通道端点余额与 TLC 清空，并核对公共节点投递记录与租户驱逐边界。
