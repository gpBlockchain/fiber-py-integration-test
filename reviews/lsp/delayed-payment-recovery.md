# Hosted LSP 延迟签名、缺授权恢复与租户出站付款

## 导读

验证 Hosted LSP 真实付款场景下的五条核心回归：
1. 延迟签名恢复（`LSP-PAYMENT-01..03`）：入站付款在等待租户承诺签名超过普通 30 秒 ACK 活动阈值（在线等待、SDK 完全离线零请求、A 等待期间 B 并发完成）后，通道不被误关且恢复后各笔只结算一次。
2. 缺本地授权拒签后的同进程恢复（`LSP-PAYMENT-04`）：hash-only 发票未预授权时真实 SDK 拒签且不泄露 preimage，同一进程显式补授权后经自然重连恢复原请求、安全释放 preimage 完成付款，且同一通道可继续完成下一笔。
3. Hosted 外部签名租户出站付款（`LSP-PAYMENT-05`）：A 经 T trampoline 向普通节点 P 发起单笔出站付款，核对首跳/终跳 TLC、实际费用、四端资金守恒、一次经济结算与 5 秒稳定窗口。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的活动超时豁免、SDK 授权校验、安全释放 preimage 及 tenant `send_payment` 实现。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

## 需要你决定

五条用例和预期已确认并映射到：
- [test_delayed_payment_recovery.py](../../test_cases/fiber/devnet/lsp/test_delayed_payment_recovery.py)（`LSP-PAYMENT-01..03`）
- [test_payment_authorization_recovery.py](../../test_cases/fiber/devnet/lsp/test_payment_authorization_recovery.py)（`LSP-PAYMENT-04`）
- [test_hosted_outbound_payment.py](../../test_cases/fiber/devnet/lsp/test_hosted_outbound_payment.py)（`LSP-PAYMENT-05`）

## 用例

拓扑为 P—T—A（`LSP-PAYMENT-03` 含租户 B，共用 P–T 公共通道）；A–T/B–T 为双方各 500 CKB 的私有外部签名通道，P–T 为 1,000 CKB 公共通道。`LSP-PAYMENT-01..03` 在 `CompleteReceivedCommitment` 检查点冻结 A 签名，连续观察至少 35 秒（超过普通 30 秒活动阈值），再放行原签名核对四端/六端余额、TLC 清理与 5 秒稳定窗口；`LSP-PAYMENT-04` 在不重启 SDK、不重发付款的前提下于同进程补授权；`LSP-PAYMENT-05` 由 P 创建 1,000,000 Shannon 发票，A 调用 `authorize_payment` 并仅发起一次 `send_payment`，观察自身 `get_payment.payment_preimage` 后完成本地 `fulfill`。单条用例耗时约 1.5–3 分钟。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-PAYMENT-01` | - [x] P 真实支付 A 一次；A 的 SDK 在线，在目标 `CompleteReceivedCommitment` 签名未应用且 T 已等 ACK 后，持续扣留并观察至少 35 秒，再提交原 SDK 签名和放行后续签名 | 等待期间原请求和通道保留、原付款未完成、funding 未花费；恢复后原付款 `Success`、发票 `Paid`、TLC/锁定额/待签清空，四端余额与实际费用一致并稳定至少 5 秒 | 将用户正常延迟签名误判为通道失活，或恢复只返回 `Applied` 却丢付款、重复结算 | P1 |
| `LSP-PAYMENT-02` | - [x] P 真实支付 A 一次并到达同一检查点；结束 SDK，确认原 WS 两侧及在途请求均结束后，至少 35 秒完全不请求 A，再用原存储启动并核对原请求和签名后恢复 | 无租户查询的完整窗口内公共侧通道和原付款仍保留；新 PID 的订阅实际补发同一完整请求、首个签名体与原件一致且身份/授权未重建；原付款按共同资金断言完成并稳定 | 保护依赖持续查询或残留订阅保活，或重启靠重新授权、重发付款掩盖恢复丢失 | P1 |
| `LSP-PAYMENT-03` | - [x] A、B 通道先就绪；P 向 A 付款并扣住同一检查点，在 A 持续等签至少 35 秒期间向 B 支付另一张发票，确认 B 已完成且 A 仍未放行，再恢复 A | B 必须先 `Success`/`Paid` 且自身 TLC 清理，A 同时仍为原待签/未付款；共享 P–T 只结算 B 并保留 A 锁定额；A 随后成功，六端余额、两笔费用及 T 净收入分别准确且稳定 | 单租户签名等待阻塞其他租户付款，或共享余额/付款上下文串单、漏扣或重复扣款 | P1 |
| `LSP-PAYMENT-04` | - [x] P 向 A 的 hash-only 发票发送一次付款，A 的 SDK 缺本地授权而真实拒签；在同一 SDK 进程补入同 hash 正确授权，经自然重连恢复原请求并安全释放 preimage，原付款完成后在原两条通道再付一笔新 hash | 补授权前无目标签名提交或 preimage 释放；同 PID、新 WS 实际交付原 R，补授权后 SDK 首次实际提交 `Applied`；两笔均 `Success`/`Paid`，逐笔及累计四端资金/实际费用守恒，原通道和 funding 保持、TLC/锁定/待签清空并各稳定至少 5 秒，原付款历史终态及费用不变 | 无授权状态被误签或提前泄露 preimage，拒签后无法恢复、需要重启/重发掩盖问题，或后续付款串单及重复结算 | P0 |
| `LSP-PAYMENT-05` | - [x] P（普通节点）用自身 preimage 签发金额 `a=1,000,000` 的普通发票；A 的真实 external-signer 通道和 P–T 路由就绪；A 经 tenant token 只发起一次 `send_payment`，TLC 接纳后取得并核对 preimage 再完成本地 fulfillment 授权 | A payment `Success`、P invoice `Paid`；A 扣款、P 收款、T 净收入与实际费用一致，只发生一次经济结算；终态无未终止目标 TLC、无待签、锁定额归零，P 只结算一次、只增加发票额一次，状态/余额/费用稳定后不再变化 | 把 Inflight 当成功、把授权/首跳金额当实际费用、重复结算或重复 TLC、A 创建发票/方向写反，或只看 `Success`/`Paid` 不看资金 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 原付款延迟签名恢复
  - 在线等待至少 35 秒并完成原付款：LSP-PAYMENT-01 [primary] -> SPEC-01
  - SDK 离线且零查询等待至少 35 秒后原存储恢复：LSP-PAYMENT-02 [primary] -> SPEC-01, SPEC-02
  - A 等待期间 B 先完成，随后恢复 A 并核对六端账本：LSP-PAYMENT-03 [primary] -> SPEC-01, SPEC-03
- 缺授权后的同进程显式批准恢复
  - 无授权真实拒签、补授权自然恢复原付款及下一笔付款：LSP-PAYMENT-04 [primary] -> SPEC-04
- Hosted 外部签名出站付款
  - A→T→P 单笔出站付款、费用与一次经济结算核对：LSP-PAYMENT-05 [primary] -> SPEC-05
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：跨普通 ACK 活动阈值保留原付款与通道

- Condition: A 停在含目标入站 TLC 的 `CompleteReceivedCommitment` 且 T 正在等待 ACK，业务安全截止仍有余量。
- Expected: 持续等待超过 35 秒后原通道、待签请求与付款保持；恢复原签名后原付款仅结算一次。
- Observable: 目标请求/签名、T 日志中的 `set_waiting_ack(true)` 证据、CKB funding cell 仍 live、支付/发票终态及四端余额。
- Basis: [channel.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs) · [hosted-lsp-remote-signer.md](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/docs/notes/hosted-lsp-remote-signer.md)
- Source: explicit
- Testing: required

### SPEC-02：离线等待不依赖租户轮询或活跃连接

- Condition: A SDK 退出且原 WS/HTTP 全部关闭，连续至少 35 秒零租户请求。
- Expected: 公共节点不提前关闭通道；以原文件存储启动的新 SDK 恢复原请求与相同提交体并完成原付款。
- Observable: 离线期零 HTTP/WS/控制请求审计、公共侧通道与链上 live 采样、新 PID 订阅交付及最终账本。
- Basis: [hosted-lsp-remote-signer.md](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/docs/notes/hosted-lsp-remote-signer.md)
- Source: explicit
- Testing: required

### SPEC-03：单租户等待签名不阻塞其他租户付款

- Condition: A 持续扣留签名期间，P 经共享 P–T 通道向 B 发起另一笔付款。
- Expected: B 在 A 放行前先完成 `Success`/`Paid` 且释放自身 TLC，共享通道保留 A 锁定额；A 恢复后六端余额与 T 净路由费准确。
- Observable: B 已完成且 A 仍待签的混合采样、两笔费用及最终六端余额守恒。
- Basis: [channel.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs)
- Source: explicit
- Testing: required

### SPEC-04：缺授权拒签后在同一 SDK 进程显式补授权恢复

- Condition: A 的 hash-only 发票未在 SDK 预授权，真实付款触发 SDK 拒签且 SDK 保持在线。
- Expected: 补授权前零签名提交、零 preimage 释放；同进程补入授权后自然重连收到原请求并首次 `Applied`，经独立链验证安全释放 preimage 完成原付款，随后同通道第二笔付款亦成功。
- Observable: SDK 拒签日志、无未授权审计、同 PID 自然重连交付、首次 `Applied`、独立链验证审计及两笔逐笔/累计四端资金。
- Basis: [commitment.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lsp-sdk/src/commitment.rs) · [SDK EventStream](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/tests/fiber-lsp-sdk-agent/src/events.rs)
- Source: explicit
- Testing: required

### SPEC-05：Hosted 外部签名租户单笔出站付款

- Condition: P 签发普通发票，A 预授权出站精确首跳金额并经 T trampoline 仅调用一次 `send_payment`。
- Expected: A 经自身 `get_payment.payment_preimage` 观察到原像后完成本地 fulfill，A payment `Success`、P invoice `Paid`，A 扣款 `u`、P 收款 `a`、T 净收 `f = u - a = get_payment.fee`，无残留活动 TLC 且稳定 5 秒不变。
- Observable: A/T/P 四端通道快照、节点 trace 中的两段 `AddTlc` 记录、`get_payment` 与 `get_invoice` 终态及 5 秒稳定样本。
- Basis: [hosted-lsp-remote-signer.md](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/docs/notes/hosted-lsp-remote-signer.md) · [payment_preimage.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/lsp/tests/signer_isolation/payment_preimage.rs)
- Source: explicit
- Testing: required

## 验证设计

- **独立隔离与零环境变量**：五条用例均使用独立 FNN 节点与自动清理的临时目录，无须任何手动环境变量即可通过标准 `pytest` 直接运行。
- **纯黑盒链与合约验证**：`LSP-PAYMENT-04` 复用 `prepare_hosted_commitment_contract` 对齐 devnet 承诺锁合约，通过公开 `opening_context` 核对 epoch 延迟，并用独立 CKB RPC 代理校验安全释放路径。
- **资金与一次结算判据**：严格区分通道 `local_balance` 与 `offered_tlc_balance`/`received_tlc_balance`；每笔付款核对唯一调用次数、两段 TLC 与四端/六端镜像守恒及 5 秒完整稳定采样。
