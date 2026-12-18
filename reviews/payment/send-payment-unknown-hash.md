# 多跳无发票未知 `payment_hash` 付款用例

## 导读

- **这个改动要做什么**：补强三跳链路中发起方向无对应发票的收款方发送未知付款哈希的回归验证，确认发起端确实能受理并发出、中继端确实会转发给收款端、收款端会在链下立即拒收，且两条通道都不会因此触发强制关闭。
- **行为变化**：不涉及 Fiber 产品代码改动。原有集成测试仅等待发起端付款变为失败，未校验中继是否真正转发给收款端、未核对收款端拒收原因，也未从两端确认通道状态、余额或后续支付可用性；调整后覆盖完整的双端与链上状态断言，适用于 `v0.11.0` 系列及 `develop` 的真实节点。
- **最怕出什么问题**：发起端或中继端在本地就误拒而掩盖真实转发路径；收款端未立即拒收导致 TLC 挂起到期；未知哈希拒收误触发 `B-C` 或 `A-B` 强制关闭、留下活跃 TLC 残留或扣减余额；或该失败污染发起端路由记忆，导致后续合法支付无法再经同一路径成功。
- **能测到什么**：在本地 devnet 上通过三个未修改的真实节点与公开 JSON-RPC、CKB `get_live_cell` 及节点错误日志，覆盖发起受理、中继转发到收款端、收款端链下立即拒收、三端四视角通道状态与余额不变、链上 funding cell 未被花费，以及后续合法发票支付成功与余额守恒。
- **测不到的**：精确注入 P2P 消息时序、时钟偏差触发的到期检查以及恶意回环路由不在本轮范围内；`keysend=true` 同时携带 `payment_hash` 的参数拒绝已由 Fiber 上游测试覆盖。

依据：owner `gp` 在 Discord 的需求指示；Fiber 源码 `crates/fiber-json-types/src/payment.rs`（`send_payment` 允许 `keysend=false`、省略 `invoice` 并显式传入 `payment_hash`）、`crates/fiber-lib/src/fiber/channel.rs`（无发票且无原像时记录缺失原像错误并返回 `IncorrectOrUnknownPaymentDetails`，以及失败 TLC 以 `RemoveAckConfirmed` 保留至下一次承诺更新时清理）、`crates/fiber-lib/src/fiber/history.rs`（末跳 `IncorrectOrUnknownPaymentDetails` 不再重试且不惩罚健康路径）、`crates/fiber-lib/src/fiber/tests/channel.rs`（直连未知哈希基线测试）；测试仓库既有 [test_payment_hash.py](../../test_cases/fiber/devnet/send_payment/params/test_payment_hash.py)。

## 需要你决定

无（owner `gp` 已明确要求补充本场景并授权直接提交 PR 进入 review）。

## 用例

公共约定：
- **拓扑与角色**：独立 `FiberTest` 环境，三台未修改的 `CURRENT_DEV` 节点组成 `A (sender) - B (relay) - C (receiver)`；`A-B` 与 `B-C` 各开一条 `500 CKB` 公开通道，双端确认 `ChannelReady` 且 `A` 同步两条图通道。
- **双端观察**：所有轮询与查询使用单次尝试客户端（`try_count=1`、超时 `10s`），避免 RPC 重试掩盖故障；分别从 `A`、`B`、`C` 独立调用 `list_channels(include_closed=true)` 与 `list_channels(only_pending=true)`，不以 `A` 的结果代替 `B`/`C`。
- **失败 TLC 清理口径**：Fiber V2 对失败移除的 TLC 会先将 `offered_tlc_balance` / `received_tlc_balance` 归零，并在 `pending_tlcs` 中保留 `RemoveAckConfirmed` 记录直到下一次承诺更新时清理；因此在未知哈希失败后先核对无活跃 TLC 且 `B-C` 两端 `RemoveAckConfirmed` 记录与该哈希匹配，在后续合法发票支付完成后再核对四端 `pending_tlcs` 完全为空。
- **耗时预算**：整条用例约 1–2 分钟（含三节点启动、通道确认、图同步与两笔支付）。通道就绪与图同步上限各 `120s`，付款终态与 TLC 清理上限各 `60s`，日志刷新等待上限 `10s`；全部不依赖 `CHECK_CHANNELS_INTERVAL`（debug `3s` / release `60s`），且远小于默认 TLC 到期差（中继 `4h`、末跳 `24h`）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `UPH-01` | - [x] 在 `A - B - C` 两条 `500 CKB` 公开通道均双端 `ChannelReady` 且图同步后，确认 `C` 本地对随机 32 字节 `payment_hash` 无任何发票（`get_invoice` 报 `invoice not found`）；`A` 以 `target_pubkey=C`、`amount=100 CKB`、`payment_hash=<随机值>`、`keysend=false` 且不传 `invoice` 调用 `send_payment`；失败并清零活跃 TLC 后，由 `C` 新建 `10 CKB` 普通发票并由 `A` 正常支付（预计 1–2 分钟） | **发起方 A**：`send_payment` 返回有效记录（无 RPC 报错、匹配 `payment_hash`、状态为 `Created` 或 `Inflight`），在 `60s` 内且早于末跳 TLC 到期时间变为 `Failed`，`failed_error` 为 `IncorrectOrUnknownPaymentDetails`、无原像。**中继 B 与收款 C**：`B-C` 两端最新承诺交易哈希均推进，`B-C` 两端出现该哈希且状态分别为 `Outbound/Inbound` 的 `RemoveAckConfirmed` TLC，`C` 日志记录缺失原像与 `FinalIncorrectPaymentHash` -> `IncorrectOrUnknownPaymentDetails`（含 `B-C` 通道 ID），`B` 日志无 `FinalIncorrectPaymentHash`。**双端通道与链上**：`A`、`B`、`C` 均无新增关闭或 pending 通道，四端视角均为 `ChannelReady`、无 `shutdown_transaction_hash`/`failure_detail`、在途 TLC 余额归零、本地与远端余额不变、`C` 仍查无该发票，且 `A-B`/`B-C` funding outpoint 在 CKB（含 tx pool）仍为 `live`。**后续可用性**：`10 CKB` 合法发票支付成功且 `C` 发票变为 `Paid`，四端 `pending_tlcs` 清空为 `[]`，四端余额按本金与中继转发费精确更新，通道仍 `ChannelReady` 且 funding cell 仍 `live` | 未知哈希被本地拦截未走完转发链路、收款端未立即拒收导致挂起到期、触发 `B-C`/`A-B` 强制关闭、残留活跃 TLC 或扣款，或后续合法支付受阻 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 多跳 `A - B - C` 发送未知 `payment_hash`（无发票、`keysend=false`）
  - 发起受理、中继转发、收款端立即链下拒收，双端无强关且后续合法支付成功：UPH-01 [primary] -> SPEC-01, SPEC-02, SPEC-03
  - `keysend=true` 同时携带 `payment_hash`：[not_applicable] — 不符合用例偏好：已由 Fiber 上游测试覆盖的参数校验拒绝。
  - 时钟偏差 `check_tlc_expiry` 与恶意回环路由：[not_applicable] — 不符合用例偏好：超出本轮需求范围。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：发起端受理无发票未知哈希并在收款端立即链下拒收

- Condition: `A - B - C` 路由可达，`C` 本地不存在与该 `payment_hash` 对应的普通或 hold 发票或原像；`A` 以 `keysend=false`、不传 `invoice` 发送指定 `payment_hash` 与正金额。
- Expected: `A` 的 `send_payment` 不在本地参数校验阶段报错，而是进入发起流程；`B` 将 TLC 转发至 `C`；`C` 因缺少发票与原像在远早于 TLC 到期时间前于链下拒绝，向 `A` 返回 `IncorrectOrUnknownPaymentDetails`，付款终态为 `Failed` 且无原像。
- Observable: `A` 的 `send_payment` 与 `get_payment` 返回、`B-C` 两端最新承诺交易哈希推进与 `RemoveAckConfirmed` TLC（含到期时间早于比较）、`C` 节点 `node.log` 的缺失原像与 `FinalIncorrectPaymentHash` 错误日志。
- Basis: Fiber `crates/fiber-json-types/src/payment.rs` 与 `crates/fiber-lib/src/fiber/channel.rs` 对无发票未知哈希的处理定义，以及 owner `gp` 的需求说明。
- Source: explicit
- Testing: required

### SPEC-02：未知哈希拒收不触发强制关闭或余额变动

- Condition: `SPEC-01` 中的未知哈希付款失败并完成链下移除确认。
- Expected: `A-B` 与 `B-C` 在各自两端均保持 `ChannelReady`，不产生关闭或 pending 通道、不残留活跃 TLC、不扣减任何一方余额，链上 funding outpoint 未被花费。
- Observable: `A`、`B`、`C` 各自的 `list_channels(include_closed=true)` 与 `list_channels(only_pending=true)`，以及 CKB `get_live_cell(..., include_tx_pool=true)`。
- Basis: Fiber `crates/fiber-lib/src/fiber/channel.rs` 对正常 `RemoveTlcFail` 的链下结算语义及双端验证要求。
- Source: explicit
- Testing: required

### SPEC-03：未知哈希拒收后通道与路由仍可用于后续合法支付

- Condition: `SPEC-02` 验证完成后，`C` 创建新的普通发票并由 `A` 自动路由支付。
- Expected: 支付经 `A -> B -> C` 成功，`C` 发票变为 `Paid`，此前保留的失败 TLC 记录在后续承诺更新后清空，四端余额按金额与中继手续费精确更新。
- Observable: `A` 的 `get_payment`（含 `fee` 与 `payment_preimage`）、`C` 的 `get_invoice`、`A`/`B`/`C` 的 `list_channels(include_closed=true)` 及 CKB `get_live_cell`。
- Basis: Fiber `crates/fiber-lib/src/fiber/history.rs` 对 `IncorrectOrUnknownPaymentDetails` 不惩罚健康通道的规则与 `channel.rs` 承诺更新清理规则。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：随机 `payment_hash` 由测试生成，在发款前通过 `C` 的 `get_invoice` 独立确认缺失；通道余额与承诺哈希以发款前四端快照为基线；后续支付的预期转发费按 `B-C` 通道的 `tlc_fee_proportional_millionths` 独立向上取整计算（`(amount * rate + 999_999) // 1_000_000`）；链上 funding outpoint 通过 `get_live_cell_with_include_tx_pool` 独立核对。
- **实际入口与观察**：复用 `test_cases/fiber/devnet/send_payment/params/test_payment_hash.py::TestPaymentHash::test_payment_hash_not_exist`（属于现有 `Makefile` 与 `fiber.yml` 的 `fiber_test_send_payment_params_path` 套件），在真实 CKB 与 FNN 节点上运行，不依赖任何环境变量、私有接口或测试钩子。
- **证明边界**：同时依赖公共 RPC 通道状态（`B-C` 双端承诺哈希变化、`B-C` 与 `A-B` 上匹配的 `RemoveAckConfirmed` TLC）和 `C` 节点 `error!` 级别日志，避免仅凭 `A` 的 `Failed` 或易受日志级别影响的 `debug!` 日志下结论；`B` 与 `C` 之间的 `AddTlc` 瞬间在途态不做无屏障抓取，而是通过承诺推进、保留的 `RemoveAckConfirmed` TLC 与 `C` 拒绝日志稳定证明。
