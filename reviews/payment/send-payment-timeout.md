# `send_payment` `timeout` 截止时间强制生效用例

## 导读

- **这个改动要做什么**：`send_payment` RPC 此前接受并持久化了 `timeout`（单位：秒）参数，但付款状态机从未读取它，导致超时后仍继续发起新尝试与重试。[nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942)（修复 [nervosnetwork/fiber#1907](https://github.com/nervosnetwork/fiber/issues/1907)）以持久化字段 `created_at + timeout * 1000` 作为付款截止时间，超期后停止发起新的尝试、重试与 MPP 分片，并在超时时通过 `PaymentActor` 定时器落盘 `"Payment timed out"` 放弃决策；已发出或已排队在通道中的 TLC 不被取消，对外有效状态仍保持 `Inflight` 直至在途 TLC 结算完成，迟到的原像仍可使付款 `Success`。
- **行为变化**：
  - 未传 `timeout` 的付款行为不变；传入极大值（如 `u64::MAX`）因饱和运算不会提前超时。
  - `timeout: 0` 在非 `dry_run` 下此前被忽略并照常发出且可能成功；改动后立即返回 `Payment timed out` 错误并将付款记录为 `Failed`，而 `dry_run: true` 搭配 `timeout: 0` 仍正常返回预估路由与手续费且不落盘会话。
  - 既有集成用例 `test_cases/fiber/devnet/send_payment/params/test_timeout.py::TestTimeout::test_01` 原先断言 `timeout: 0` 付款 `Success`，与新契约冲突，须同步替换并扩充为完整的端到端超时回归套件。
- **最怕出什么问题**：
  - `timeout` 超期后仍向备用路径发起重试导致非预期扣款或误成功；
  - 已发出的在途 TLC 尚未结算时，RPC `get_payment` 或 `list_payments` 提前报告 `Failed`，诱使调用方重复付款造成双花；
  - 迟到原像在超期后到达时未能转为 `Success` 或残留过期 `failed_error`；
  - 付款方重启后错误地按重启时刻顺延截止时间，或未能重新装载截止定时器；
  - 付款真正进入终态 `Failed`（无在途通道工作）后无法对同一发票重新发起支付。
- **能测到什么**：在本地 devnet 上使用未修改的 `release` `fnn` 节点与公开 JSON-RPC（`send_payment`、`get_payment`、`list_payments`、`new_invoice`、`get_invoice`、`settle_invoice`、`cancel_invoice`、`list_channels`），以及正常运维操作（付款方停机重启、中继进程暂挂/恢复模拟慢转发），完整覆盖 `timeout: 0`（含 `dry_run` 与失败后重付）、未传与 `u64::MAX` 基线、在途持单超期保活与迟到结算、付款方重启保留原截止时间与取消收口，以及超期后收到可重试失败（`TemporaryChannelFailure`）不再切备用路径重试并允许重付的端到端红绿对照。
- **测不到的**：路由搜索恰好跨越截止时刻的内部竞态（`send_attempt` 发射前二次检查）与通道邮箱中排队 `AddTlc` 尚未返回 `AddTlcResult` 的瞬时窗口属于纯内部并发时序，无公开黑盒同步屏障，按 `AGENTS.md` 标为 `[not_applicable]`，并已核查上游 `nervosnetwork/fiber#1942` 单测（`test_attempt_built_before_timeout_is_not_dispatched_after_it`、`test_timeout_does_not_report_failure_while_an_add_is_queued`）覆盖到位。

依据：[nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942)（base `bf8a235`，head `f59043b5`，修复 [nervosnetwork/fiber#1907](https://github.com/nervosnetwork/fiber/issues/1907)）；变更文件为 `crates/fiber-types/src/payment.rs`、`crates/fiber-lib/src/fiber/payment.rs`、`crates/fiber-lib/src/fiber/payment/tests.rs`、`crates/fiber-json-types/src/payment.rs` 与 `crates/fiber-lib/src/rpc/README.md`。

## 新旧版本节点兼容性评估

- `timeout` 为付款发起方本地截止控制，**不涉及 P2P 线协议消息、链上合约或数据库存储 schema 变更**（`SendPaymentData.timeout: Option<u64>` 与 `PaymentSession.created_at` 在既有 schema 中已持久化）。
- **滚动升级与混跑影响**：新版本付款节点向旧版本中继/收款节点发起带 `timeout` 的支付时，对端完全无感知，超期后新节点不撤回已发出的 TLC，旧节点迟到结算或退回均按标准 TLC 流程正常收口；旧版本节点升级至新版本后，若旧数据目录中存在此前带 `timeout` 的未决会话，重启恢复会直接按持久化的 `created_at + timeout * 1000` 装载截止定时器并按新语义执行，无数据迁移或互操作断连风险。
- **调用方契约变更**：此前对 `send_payment` 传入 `timeout: 0` 或过短 `timeout` 的既有客户端/测试（如本仓库原 `test_timeout.py::test_01`）在升级后将受截止时间约束，需确认 `status == "Failed"` 后再重新发起同哈希付款。

## 已决定

1. 复用既有路径 `test_cases/fiber/devnet/send_payment/params/test_timeout.py`（已纳入 `Makefile` 与 `.github/workflows/fiber.yml` 的 `fiber_test_send_payment_params_path` 任务），替换原有与新语义冲突的 `test_01` 占位用例。
2. `PTO-01`、`PTO-02` 共享双节点拓扑使用 `SharedFiberTest` 降低启停开销；`PTO-03`（付款方重启）与 `PTO-04`（四节点多跳慢中继重试拦截）使用 `FiberTest` 保持隔离。
3. 所有用例均执行双端/多端独立观察：核对付款方 `get_payment` 与 `list_payments`、收款方 `get_invoice`，以及所有相关节点 `list_channels` 的余额与待结算 TLC。

## 用例

公共约定：
- **测试层与二进制**：未修改的 `CURRENT_DEV`（`release` 构型 `fnn`）与本地 CKB devnet，无需额外环境变量。
- **独立客户端**：付款与状态查询均将 `try_count=1`、`timeout=15`，避免客户端隐式重试掩盖错误。
- **耗时预算**：`PTO-01` 约 `25s`、`PTO-02` 约 `15s`（复用共享拓扑）、`PTO-03` 约 `65s`（含重启与 `10s` 截止等待）、`PTO-04` 约 `95s`（含四节点建链、图同步、`4s` 中继暂挂与重付）；全部等待均有显式上限且不依赖 `60s` 周期巡检。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `PTO-01` | - [x] 双节点公开通道 `sender - receiver`（`500 CKB`）就绪后，`receiver` 新建 `10 CKB` 普通发票。1）`sender` 以 `timeout=0` 且 `dry_run=true` 调用 `send_payment`；2）`sender` 以 `timeout=0`（非 `dry_run`）调用 `send_payment`；3）`sender` 对同一发票改用 `timeout=60` 再次调用 `send_payment`；4）再分别用两张新发票验证省略 `timeout` 与 `timeout=u64::MAX`（预计 `25s`） | 1）`dry_run` 成功返回路由与费用，`sender` 查无该付款会话，`receiver` 发票保持 `Open`，双端余额不变；2）非 `dry_run` `timeout=0` 立即报错 `Payment timed out`，`sender` `get_payment` 为 `Failed`、`failed_error` 含 `Payment timed out`、`fee=0`、`list_payments(status=Failed)` 包含该哈希，`receiver` 发票仍 `Open`，双端无在途 TLC 且余额不变；3）改用 `timeout=60` 重付同一发票成功，`failed_error` 清空，`receiver` 发票 `Paid`，双端通道余额精确移动 `-10 / +10 CKB`；4）省略 `timeout` 与 `timeout=u64::MAX` 均正常 `Success` 且双端余额守恒 | `timeout=0` 未拦截或误伤 `dry_run`、超期失败后锁死同一哈希无法重付、未设置或极大 `timeout` 发生整数溢出导致误超时 | P0 |
| `PTO-02` | - [x] 双节点公开通道 `sender - receiver`（`500 CKB`）就绪后，`receiver` 用自选原像的哈希创建 `10 CKB` 持单发票；`sender` 以 `timeout=4` 发起支付，待 `receiver` 发票 `Received`、`sender` 付款 `Inflight` 后等待超过 `4s` 截止时间（`<20s`，远早于 `60s` 周期巡检）；随后在超期后：1）检查 `get_payment` 与 `list_payments`；2）尝试对同一发票重复调用 `send_payment`；3）由 `receiver` 调用 `settle_invoice` 迟到结算（预计 `15s`） | 超期后 `sender` `get_payment` 记录 `failed_error` 含 `Payment timed out`，但状态仍保持 `Inflight`；`list_payments(status=Inflight)` 包含该哈希且 `list_payments(status=Failed)` 不包含它，`receiver` 发票保持 `Received`；超期期间对同一发票重复 `send_payment` 被 RPC 拒绝（无双付）；迟到 `settle_invoice` 后 `receiver` 发票变为 `Paid`，`sender` `get_payment` 转为 `Success`、返回正确原像且 `failed_error` 清空，`list_payments(status=Success)` 包含该哈希且 `Inflight` 列表不再包含，双端通道余额精确移动 `-10 / +10 CKB` 且无在途 TLC | 超期后在途 TLC 被提前报告为 `Failed` 诱发重复付款、`list_payments` 与 `get_payment` 状态口径不一致、缺少截止定时器导致 `60s` 前不落盘超时，或迟到原像无法正常转为 `Success` | P0 |
| `PTO-03` | - [x] 独立双节点公开通道 `sender - receiver`（`500 CKB`）就绪后，`receiver` 创建 `10 CKB` 持单发票；`sender` 以 `timeout=10` 发起支付，待 `receiver` `Received`、`sender` `Inflight` 后记录 `created_at`；停机 `sender`、等待 `3s` 后重启并重连 `receiver`；等待原 `created_at + 10s` 截止时间到达并观察状态，随后由 `receiver` 调用 `cancel_invoice`（预计 `65s`） | `sender` 重启后保留原始 `created_at` 与 `Inflight` 状态，且按原始 `created_at + 10s`（未因重启顺延）触发超时，在 `get_payment` 记录 `failed_error` 含 `Payment timed out` 的同时保持 `status=Inflight`、`list_payments(status=Inflight)` 包含它且 `list_payments(status=Failed)` 排除它，`receiver` 发票仍 `Received`；`cancel_invoice` 后 `receiver` 发票 `Cancelled`，`sender` `get_payment` 与 `list_payments(status=Failed)` 转为 `Failed`，双端待结算 TLC 清零且余额与发款前完全一致 | 付款方重启后未重新装载截止定时器或错误顺延截止时间，或持单取消后状态与双端余额无法干净收口 | P0 |
| `PTO-04` | - [x] 独立四节点菱形拓扑：`sender - relay_primary - receiver`（每段 `500 CKB`，`relay_primary -> receiver` 费率 `0`）与备用路径 `sender - relay_backup - receiver`（每段 `500 CKB`，`relay_backup -> receiver` 费率 `5000`），`sender` 同步全部 4 条图通道；先由 `relay_primary` 向 `receiver` 支付 `490 CKB` 使 `relay_primary -> receiver` 仅剩 `10 CKB` 出站余额（`sender` 仍经 `dry_run` 首选 `fee=0` 主路）；`receiver` 创建 `20 CKB` 普通发票（非 MPP）。1）暂挂 `relay_primary`（`SIGSTOP`），`sender` 以 `timeout=4` 发起支付，待超过 `4s` 且 `sender` 记录 `Payment timed out`（仍 `Inflight`）后恢复 `relay_primary`（`SIGCONT`），使其返回可重试错误 `TemporaryChannelFailure`；2）确认终态后，`sender` 对同一发票在不设 `timeout` 下重新支付（预计 `95s`） | 1）`relay_primary` 恢复并返回 `TemporaryChannelFailure` 后，因已超 `4s` 截止时间，`sender` 不再切往 `relay_backup` 重试，付款转为 `Failed`、`failed_error` 含 `Payment timed out`、`fee=0`、`list_payments(status=Failed)` 包含该哈希；`receiver` 发票仍 `Open`；全部 4 条通道在四端视角下待结算 TLC 均清零且余额与发款前完全一致（`relay_backup` 未被触碰）；2）对同一发票重付后，`sender` 自动改道 `relay_backup` 并 `Success`，`receiver` 发票 `Paid`，`sender - relay_backup - receiver` 双端余额按 `20 CKB` 本金与中继费精确更新，`relay_primary` 两条通道余额不变 | 超过 `timeout` 后收到可重试通道错误仍继续切备用路径重试并误成功，或超时失败后无法安全重付同一发票 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `send_payment` `timeout` 参数与截止时间强制执行
  - 边界参数与重付契约
    - `timeout=0`（`dry_run=true` 通过、非 `dry_run` 立即失败并允许重付）与省略/`u64::MAX` 基线：`PTO-01` [primary] -> `SPEC-01`, `SPEC-04`
  - 在途 TLC 跨截止时间
    - 未取消已发出 TLC、对外保持 `Inflight`、拒绝重复发送、迟到结算成功：`PTO-02` [primary] -> `SPEC-02`
    - 付款方进程重启保留持久化截止时间，取消后干净失败并退回余额：`PTO-03` [primary] -> `SPEC-02`, `SPEC-03`
  - 超期后停止重试
    - 超期后收到可重试 `TemporaryChannelFailure` 不再切备用路径重试，终态 `Failed` 后可重付：`PTO-04` [primary] -> `SPEC-01`, `SPEC-04`
  - [not_applicable] 路由搜索耗时跨越截止时刻后的发射前拦截 — 纯内部竞态时序，无公开黑盒同步屏障；已核查上游 PR 单测 `fiber::payment::tests::test_attempt_built_before_timeout_is_not_dispatched_after_it` 覆盖到位
  - [not_applicable] 通道邮箱排队 `AddTlc` 尚未收到 `AddTlcResult` 期间跨越截止时间不提前报 `Failed` — 依赖进程内邮箱未送达中间态，无公开黑盒稳定停留点；已核查上游 PR 单测 `fiber::payment::tests::test_timeout_does_not_report_failure_while_an_add_is_queued` 覆盖到位
  - [unanalysed] 付款方崩溃落盘 `Created` 会话且尚无首笔尝试后跨超时重付 — 需在写库与首尝试之间精确注入崩溃，超出黑盒常规运维范围；上游 `nervosnetwork/fiber#1923` 亦正在消除孤儿 `Created` 会话
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：截止时间后不再发起新尝试或重试

- Condition: `send_payment` 指定非空 `timeout`（秒），且当前时间 `>= created_at + timeout * 1000`（包含 `timeout = 0` 的非 `dry_run` 请求，以及首笔尝试在超期后收到可重试失败的场景）。
- Expected: 不再发起新尝试、重试或备用路径路由；无在途通道工作时付款转为 `Failed` 且 `failed_error` 为 `Payment timed out`（`fee = 0`）；`dry_run = true` 不受 `timeout = 0` 阻断且不落盘会话；未传 `timeout` 或 `timeout = u64::MAX` 正常完成。
- Observable: `send_payment` RPC 返回/报错、`get_payment`、`list_payments`、`get_invoice` 与多端 `list_channels` 余额及 `pending_tlcs`。
- Basis: [nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942) PR 描述、`crates/fiber-json-types/src/payment.rs`、`crates/fiber-lib/src/fiber/payment.rs`。
- Source: explicit
- Testing: required

### SPEC-02：已发出 TLC 不被取消，对外保持 `Inflight` 且允许迟到结算

- Condition: `timeout` 到达时已有已发出的在途 TLC（例如收款方持有持单发票）。
- Expected: 节点通过截止定时器落盘超时放弃决策（`failed_error` 含 `Payment timed out`），但不取消在途 TLC；`get_payment` 与 `list_payments` 均保持有效状态 `Inflight`（`list_payments(status=Failed)` 排除该付款），且拒绝同发票重复 `send_payment`；若收款方随后迟到结算，付款变为 `Success`、返回正确原像并清空 `failed_error`；若收款方取消，付款变为 `Failed` 且双端余额不变。
- Observable: `get_payment`、`list_payments(status=Inflight/Failed/Success)`、重复 `send_payment` 报错、`get_invoice` 与双端 `list_channels`。
- Basis: [nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942)、`PaymentSession::effective_status`。
- Source: explicit
- Testing: required

### SPEC-03：截止时间基于持久化字段，付款方重启不顺延

- Condition: 付款带 `timeout` 进入 `Inflight` 后，付款方节点正常停机并重启恢复。
- Expected: 恢复后的会话保留原始 `created_at`，并按 `created_at + timeout * 1000` 重新装载截止定时器，不因重启重置或顺延超时。
- Observable: 重启前后 `get_payment.created_at`、原截止窗口内触发的 `failed_error` 记录、有效状态及取消后双端收口结果。
- Basis: [nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942)、`PaymentSession::deadline`。
- Source: explicit
- Testing: required

### SPEC-04：终态 `Failed` 后允许同发票安全重付

- Condition: 带 `timeout` 的付款因立即超时（`timeout = 0`）或超期后无在途通道工作进入终态 `Failed`，且原发票仍为 `Open`。
- Expected: 调用方再次对同一发票发起 `send_payment`（使用有效 `timeout` 或省略 `timeout`）获得新会话与新截止时间，成功完成支付且双端仅发生一次资金划转。
- Observable: 二次 `send_payment` 返回、`get_payment` 终态 `Success`、`get_invoice` `Paid` 与各节点通道余额差值。
- Basis: [nervosnetwork/fiber#1942](https://github.com/nervosnetwork/fiber/pull/1942) 与 RPC 文档。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：每张发票使用测试生成的独立 32 字节原像与 SHA-256 哈希；余额断言均以发款前双端/四端快照为基线，多跳中继费按 `tlc_fee_proportional_millionths` 独立向上取整计算（`(amount * rate + 999_999) // 1_000_000`）；`PTO-04` 在发款前先以 `dry_run` 独立验证 `sender` 会首选 `fee = 0` 的 `relay_primary` 路径，并通过 `relay_backup` 通道余额在超期失败前后严格不变证明未发生备用路径重试。
- **实际入口与观察**：通过 `test_cases/fiber/devnet/send_payment/params/test_timeout.py` 驱动未修改的 `release` `fnn` 与 CKB devnet，仅调用公开 JSON-RPC 与进程启停/暂挂恢复（`SIGSTOP`/`SIGCONT`，置于 `try/finally` 确保无滞留挂起进程）。
- **缺陷敏感性**：以相同用例对修复前基线 `bf8a235` 与修复提交 `f59043b5` 做反事实红绿对照：基线版本在 `PTO-01`（`timeout=0` 误成功）、`PTO-02`/`PTO-03`（超期后从未记录 `Payment timed out`）、`PTO-04`（超期后继续切 `relay_backup` 重试并误成功）均稳定复现缺陷，修复版本全部通过。
