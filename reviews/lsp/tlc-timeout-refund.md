# Hosted 付款方的 TLC 超时退款与资金守恒（时间加速）

## 导读

验证 Hosted 租户 A 向公共 LSP（Public T）发起单笔 1 CKB `sha256` hold 付款、全程不提供 preimage 且由 T 主动强关后，在未成熟窗口内的提前支出防护、经 `ClusterClock`（`libfaketime`）单次推进时间并挖块成熟后的自然链上退款/结算守恒，以及付款、发票与双侧通道终态的完整收敛。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 与 [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783) 的外部出资 Watchtower 结算实现。按已确认方案由时间加速替代原有 4 小时夜跑与专用 Lima VM，直接通过标准 `pytest` 在未修改 release `fnn` 上执行。

SDK 纯进程内负向校验（原 `LSP-REFUND-F2-01..04`）属于上游 `fiber-lsp-sdk` 单元测试范畴，不在本集成套件重复维护。

## 需要你决定

三条用例（`LSP-REFUND-01..03`）已映射到 [test_tlc_timeout_refund.py](../../test_cases/fiber/devnet/lsp/test_tlc_timeout_refund.py) 的同一完整生命周期。

## 用例

拓扑为 `Hosted A --(private 500/500 CKB, commitment_delay_epoch=1)--> Public T`，Watchtower 扫描周期设为 `3` 秒，A 另备 100 CKB 独立备用 Cell 用于 TLC 超时退款附加输入。整条完整生命周期（未成熟窗口 → 单次时间推进与链成熟 → 链上结算守恒 → 终态收敛与稳定）耗时约 5–6 分钟（含 Hosted A 的 300 秒远端关闭扫描周期）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-REFUND-01` | - [x] A 向 T 真实支付 1 CKB `sha256` hold 发票（不提供 preimage），双侧承诺 TLC 且 T 发票为 `Received` 后由 T 在到期前强关并确认；保持链中位时间低于 TLC 到期 `E`，连续观察至少 15 秒（覆盖多轮 3 秒 Watchtower 扫描） | 强关承诺精确花费原 funding 且携带该 TLC；整个未成熟窗口内目标 TLC 未被提前退款、兑现或最终 sweep，A 付款非 `Success` 且无 preimage，T 发票保持 `Received` | 未到期提前释放或错误清理在途 TLC 资金 | P0 |
| `LSP-REFUND-02` | - [x] 取得完整未成熟窗口后，通过 `ClusterClock` 单次推进至 `E + 60s` 并正常出块推进至真实链中位时间大于 `E` 且满足 1 epoch 承诺延迟；按 Watchtower 发出的 `ExternalFundingRequired`（兼容独立 `Tlc` 超时退款 + `Settlement` 或 T 先结算后 A 最终 sweep 两种自然路径）签名并提交直至无剩余承诺 | A 签名获 `Applied` 并完成全链结算至无剩余承诺，A 与 T 净收、费用与强关费之和精确等于 `C_fund`，每笔 A 交易费用不超过 `10,000` Shannon，A 交易附加输入仅来自 A 地址且不消费运营方资金 | 到期后无法通过 `ExternalFundingRequired` 取回 TLC 资金、漏返/重返或容量不守恒 | P0 |
| `LSP-REFUND-03` | - [x] 链上全部承诺结清后不再调时，持续观察原付款哈希、T 原发票与 A/T 双侧通道状态，收敛后再稳定观察 10 秒 | A 的 `get_payment` 收敛为 `Failed` 且无 preimage，T 的 `get_invoice` 保持 `Received`（非 `Paid`）；A 为 `Closed(UNCOOPERATIVE_REMOTE)`、T 为 `Closed(UNCOOPERATIVE_LOCAL)` 且双侧清除 `WAITING_ONCHAIN_SETTLEMENT`、关闭哈希一致、目标 TLC 已移除且连续 10 秒稳定 | 链上退款完成后付款长期挂起或误判成功、通道卡在等待链上结算 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- A→T 单笔 hold 付款、T 强关、无 preimage 超时退款（`ClusterClock` 时间加速）
  - 未成熟窗口防提前支出：LSP-REFUND-01 [primary] -> SPEC-01
  - 单次推进时间与真实链成熟后的自然退款/结算守恒：LSP-REFUND-02 [primary] -> SPEC-02
  - 付款 Failed、发票保持 Received 与双侧通道终态收敛：LSP-REFUND-03 [primary] -> SPEC-03
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：未成熟窗口保护目标 TLC 不被提前支出

- Condition: A→T 1 CKB `sha256` hold 付款已承诺且 T 在到期前强关确认，真实链中位时间仍小于到期 `E`。
- Expected: 跨多轮 Watchtower 扫描目标 TLC 不被提前退款、兑现或 sweep，付款非 `Success`，发票保持 `Received`。
- Observable: `get_block_median_time`、承诺输出链状态、`get_watchtower_signing_status`、`get_payment` 与 `get_invoice`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

### SPEC-02：真实链成熟后自然路径退款与整数容量守恒

- Condition: `ClusterClock` 单次推进至 `E + 60s` 并挖块使链中位时间超过 `E` 且满足 1 epoch 延迟。
- Expected: 无论走独立 `Tlc` 超时退款（附 `required_expiry_since` 输入）再结算或 T 先结算后 A 最终 sweep，双方均结清至无剩余承诺且整数容量精确守恒、A 交易不消费运营方资金。
- Observable: `ExternalFundingRequired`、`submit_watchtower_signature` (`Applied`)、完整链上结算交易与输入/输出容量核算。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

### SPEC-03：业务与双侧通道终态收敛

- Condition: 链上全部承诺 Cell 结清后保持自然运行、不再调时。
- Expected: A 付款变为 `Failed` 且无 preimage，T 发票保持 `Received`，双侧通道清除 `WAITING_ONCHAIN_SETTLEMENT` 并收敛至对应远端/本地强关终态，连续稳定 10 秒。
- Observable: `get_payment`、`get_invoice` 与双侧 `list_channels({"include_closed": True})`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

## 验证设计

- **标准 `ClusterClock` 替代 VM/夜跑**：直接复用仓库既有的 `ClusterClock`（`libfaketime`）与 `HostedWallet`，无需 `lsp_nightly/`、`manual_nightly` marker、Lima VM 或任何 `LSP_*` 环境变量。
- **不以墙钟代替链成熟**：时间推进后仍显式挖块并校验 `get_block_median_time(tip) >= E + 1000` 与真实 1 epoch 相对延迟，所有退款与结算均由真实 CKB 共识与 Watchtower 验证确认。
