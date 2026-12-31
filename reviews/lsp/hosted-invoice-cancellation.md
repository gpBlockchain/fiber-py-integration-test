# Hosted LSP 租户发票取消

## 导读

验证 Hosted 租户使用自身有效 tenant token 调用 `cancel_invoice` 取消未付款 `Open` hold invoice、跨租户取消隔离，以及对已有待处理 TLC 且 FNN 未持有 preimage 的 `Received` hold invoice 执行本地取消授权后取消并自然释放锁定的完整行为与资金收尾。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的租户 allowlist、发票后端分派与 SDK `authorize_cancellation` 实现。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

`Paid`/已 `Cancelled`/`Expired`/含 preimage 的 `Received` 状态边界及取消期间节点重启不在本批范围内。

## 需要你决定

三条用例和预期已确认并映射到 [test_hosted_invoice_cancellation.py](../../test_cases/fiber/devnet/lsp/test_hosted_invoice_cancellation.py)。

## 用例

拓扑为 P—T—A（`LSP-INVOICE-CANCEL-02` 额外包含租户 B 与私有通道 B–T）。所有发票均为仅传 `payment_hash` 的 hold invoice（金额 M = 1,000,000 Shannon，费用上限 10,000 Shannon），客户端保留 preimage；对已取消/待取消 hash 绝不调用 `authorize_fulfillment`、`settle_invoice` 或 `create_preimage`。正向对照付款在确认有效恢复记录后通过真实 SDK 独立链上校验与安全释放路径结算。单条用例耗时约 30–120 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-INVOICE-CANCEL-01` | - [x] A 用真实 tenant token 创建未过期的 Open hold invoice，客户端保留 preimage、SDK 仅保存付款授权；A 调用 `cancel_invoice`，再由 P 尝试付款旧发票并完成一笔新发票付款 | A 的取消返回 `Cancelled` 且查询保持；旧付款终态时 P/T/A 余额回基线、费用与 TLC 锁定额为零，旧 preimage 无提交记录；新付款按实际费用 f 正常结算 | 租户入口被 allowlist 挡住，或取消只改状态却仍能收款 | P0 |
| `LSP-INVOICE-CANCEL-02` | - [x] A/B 各有真实身份和 Open 发票；B 先用自己的 tenant token 取消 B 发票，再用同一 token 取消 A 发票，随后 P 支付 A 原发票 | B 自己的取消成功，跨租户请求被拒且 A 发票/余额/锁定额不变；A 原付款成功一次、A 收 M、P 支出 M+实际 f、T 净收入 f，最终无 TLC 锁定 | 统一入口拒绝伪装成隔离，或跨租户取消污染 A | P0 |
| `LSP-INVOICE-CANCEL-03` | - [x] A 的 payment-hash-only hold invoice 已在真实 P→T→A 付款中进入 `Received`，客户端保留 preimage、未向 FNN 提交；A 先调用 SDK `authorize_cancellation`，再用 tenant token 取消并让后台自然恢复，之后发送新付款 | 无节点 preimage 的 `Received` 允许取消；返回 `Cancelled`、原付款失败且无有效下游支出，原付款终态时各方余额回基线、费用和 TLC 锁定额为零，30 秒内不复活，新付款可正常结算 | 待处理付款继续支付已取消发票，或取消后通道被永久占用 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- Hosted 租户发票取消与资金收尾
  - A 取消自己的 Open hold invoice 后拒绝旧付款且新发票可用：LSP-INVOICE-CANCEL-01 [primary] -> SPEC-01
  - B 可取消自身发票但不能取消 A 发票，A 原发票仍可收款：LSP-INVOICE-CANCEL-02 [primary] -> SPEC-02
  - Received 且无节点 preimage 时本地授权取消并自然清理 TLC，30 秒不复活且新付款正常：LSP-INVOICE-CANCEL-03 [primary] -> SPEC-03
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：租户能取消自己的 Open hold invoice

- Condition: A 用有效 tenant token 创建仅含 `payment_hash` 的 Open hold invoice。
- Expected: `cancel_invoice` 返回 `Cancelled`，旧发票不可再被支付或结算，后续独立新发票可正常收款。
- Observable: `cancel_invoice`/`get_invoice` 返回、P 付款失败终态、四端余额回基线、preimage 零提交审计及后续新付款四端账本。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs) · [rpc/invoice.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/invoice.rs)
- Source: explicit
- Testing: required

### SPEC-02：租户取消权限严格隔离在自身命名空间

- Condition: A/B 各自持有有效 tenant token 与 Open 发票。
- Expected: B 取消自己成功，取消 A 被拒且不影响 A 发票、余额和后续正常收款。
- Observable: B 正向取消、B 跨租户拒绝及 P→T→A 原发票正常结算结果。
- Basis: [rpc/invoice.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/invoice.rs)
- Source: explicit
- Testing: required

### SPEC-03：取消无节点 preimage 的 Received hold invoice 后安全清理 TLC

- Condition: P→T→A 付款使 A 的 hash-only hold invoice 进入 `Received`，A 先调用 SDK `authorize_cancellation` 再调用 `cancel_invoice`。
- Expected: 返回 `Cancelled`，原付款安全失败、双段通道 TLC 与锁定额归零、余额回基线并在 30 秒内不复活，新发票可继续正常结算。
- Observable: `Received` 与待处理 TLC 联合前置、取消返回、原付款失败终态、30 秒稳定采样与后续新付款账本。
- Basis: [fiber/network.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/network.rs)
- Source: explicit
- Testing: required

## 验证设计

- **安全释放与审计**：正向对照发票走真实 SDK `authorize_preimage_release`（经独立 CKB 链与合约校验）后由 Agent 调 `settle_invoice`；已取消 hash 全程在 HTTP 代理审计中核对无任何 `settle_invoice`、`create_preimage` 或 preimage 泄露。
- **类级共享与隔离**：`LSP-INVOICE-CANCEL-01` 和 `03` 复用 `SharedCancellationTestBase`（单租户 A）；`LSP-INVOICE-CANCEL-02` 独立建 A/B 双租户（`CancellationTestBase`），每条用例使用独立付款哈希与资金基线核对。
