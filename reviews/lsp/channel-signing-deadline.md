# Hosted LSP 外部注资与签名安全期限边界

## 导读

验证 Hosted LSP 私有外部签名通道在两类超时边界下的黑盒行为：开通道阶段的外部注资超时、延迟提交拒绝、在途注资保活以及原注资输入被链上冲突花费后的自动中止与签名重放拒绝；付款阶段在扣住外部签名时，临近 TLC 链上安全期限（`D = expiry - 2/3 * commitment_delay_epoch`）后的晚到签名拒绝、双方自主强关保护、竞争强关败方（A 或 T）远端关闭收敛，以及未交 preimage 时已 `Received` hold invoice 的终态稳定。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的外部注资跟踪与通道签名安全期限保护实现。测试基线为 `v0.11.0`，被测 FNN 为未修改的默认 devnet release 构建；付款安全期限用例复用 `ClusterClock`（`libfaketime`）推进节点墙钟以跨越 release `4h` epoch 预留，不依赖 debug 专用 RPC 或私有存储读取。

开通道签名隔离、重试、重启与延迟付款恢复由其他评审文档分别覆盖。

## 需要你决定

12 条用例（`LSP-TIMEOUT-01..08`、`LSP-TIMEOUT-10..13`）均已映射到 [test_channel_signing_deadline.py](../../test_cases/fiber/devnet/lsp/test_channel_signing_deadline.py)。

## 用例

公共 LSP 记为 T，普通付款节点记为 P，Hosted 租户记为 A（持有独立客户端签名驱动、租户 Biscuit 与私有通道 A–T）。开通道边界用例将 `funding_timeout_seconds` 设为 `180` 秒、`external_funding_timeout_seconds` 设为 `60` 秒；付款安全期限用例在 P→T→A 真实通道上向 A 的 hold invoice 发起 trampoline 付款，并通过 `ClusterClock` 推进到 A–T 的安全期限 `D` 之后观察 release 周期检查（`CHECK_CHANNELS_INTERVAL = 60s`）与远端关闭扫描（`CHECK_CHANNELS_SHUTDOWN_INTERVAL = 300s`）。

开通道用例单条耗时约 60–240 秒；付款安全期限用例单条耗时约 30–120 秒，其中等待远端关闭收敛的 `LSP-TIMEOUT-12` 与 `LSP-TIMEOUT-13` 单条耗时约 180–420 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-TIMEOUT-01` | - [x] A 发起私有外部注资开通道（`external_funding_timeout_seconds=60`、`funding_timeout_seconds=180`），不提交已签钱包注资交易，等待外部注资期限到达 | 约 60 秒后、远早于 180 秒开通道窗口，A 与 T 两侧均清理临时通道并落盘 `Closed(FUNDING_ABORTED)` 且带非空 `failure_detail` 与空 `channel_outpoint`；原注资交易的钱包输入在 CKB 上保持未花费 | 外部注资超时不触发或拖延至总开通道超时，导致双方通道长期滞留 | P0 |
| `LSP-TIMEOUT-02` | - [x] 复现 `LSP-TIMEOUT-01` 使开通道中止后，A 用钱包签署原注资交易并调用 `submit_signed_funding_tx` 晚交 | 晚交 RPC 返回错误、无成功结果；A 的活动通道列表与 `FUNDING_ABORTED` 记录均无变化，原钱包输入保持未花费 | 已中止通道接受晚到外部注资并复活或误广播资金 | P0 |
| `LSP-TIMEOUT-03` | - [x] A 完成初始承诺后暂停挖块，在 60 秒外部注资期限内提交有效已签注资交易使其进入 CKB 交易池，保持未确认超过 65 秒后再恢复挖块 | 越过 60 秒外部注资期限后原注资交易留在交易池、A 与 T 均保持在途开通道且不中止；恢复挖块后该原注资交易上链确认，A–T 双方到达 `ChannelReady` | 旧外部注资定时器未取消，误中止已合法提交的在途注资交易 | P0 |
| `LSP-TIMEOUT-04` | - [x] A 完成初始承诺并按时提交有效已签注资交易，但代理阻止原注资交易进入 CKB；先等待越过 180 秒确认通道仍待开，再在 CKB 广播并确认花费同一钱包输入的冲突交易并推进至跟踪深度（4 块） | 原输入仍存活时即使超过 180 秒也不误中止；冲突交易确认并满足 4 块深度与链上追踪轮询后，A 自动中止为 `Closed(FUNDING_ABORTED)` 且 `failure_detail` 指向输入已被其他已确认交易花费，活动通道清除 | 未被双花的在途注资被提前中止，或已被链上双花后通道永久卡死 | P0 |
| `LSP-TIMEOUT-05` | - [x] 在 `LSP-TIMEOUT-04` 触发链上冲突花费自动中止前保存 A 已获 `Applied` 的真实开通道签名体；中止完成后由 A 直连 FNN 原样重放一次该签名请求并持续观察 5 秒 | 重放请求被 FNN 明确拒绝（通道不存在）；拒绝后连续 5 秒内 `FUNDING_ABORTED` 历史、空活动通道、签名订阅流及链上冲突花费状态均与基线一致 | 已中止通道接受旧签名重放或触发异常状态/广播 | P1 |
| `LSP-TIMEOUT-06` | - [x] 在 P→T→A 上扣住 A 签名门，向 A 的 hold invoice 发起真实付款，依次推进至检查点 A（TLC 可见、发票 `Open`）、检查点 B（含 TLC 完整承诺已签、`SendRevokeAndAck` 扣住、发票 `Open`），再放行后续全部签名 | 两个检查点均稳定满足对应状态与完整承诺记录；放行全部签名后 hold invoice 转为 `Received` 且签名状态回到 `NoSignatureRequired` | 付款签名检查点夹具失效或 hold invoice 无法正常推进至 `Received` | P1 |
| `LSP-TIMEOUT-07` | - [x] 到达检查点 B 后将 `ClusterClock` 推进越过 A–T 签名安全期限 `D`，随后向 FNN 直交被扣留的撤销签名体 | 晚交签名返回 RPC 错误且不被应用，A 最新承诺哈希保持不变；双方在 `D` 后触发真实链上强关（赢家花费原注资并在 CKB 确认），最终 A 签名状态清为 `NoSignatureRequired` | 超过安全期限后仍应用晚到签名，或未触发强关保护导致资金暴露 | P0 |
| `LSP-TIMEOUT-08` | - [x] 到达检查点 A（旧无 TLC 承诺）后暂停挖块并隔离 T 竞争广播，不提交任何新签名并将 `ClusterClock` 推进越过 `D`；确认 A 广播旧承诺、T 广播被拦截后恢复挖块，待 A 本地强关完成再提交一次原签名并观察 5 秒 | A 在无任何签名提交下自主进入 `ShuttingDown` 并广播旧无 TLC 承诺；链上确认后 A 收敛至 `Closed(UNCOOPERATIVE_LOCAL)` 且清除待签请求；随后提交原签名被拒绝，连续 5 秒通道、签名状态与记录不变 | 租户离线不提交签名时不触发自主保护，或关闭后旧签名复活请求 | P0 |
| `LSP-TIMEOUT-10` | - [x] 到达检查点 B（含目标 TLC 的完整承诺）后暂停挖块并隔离 T 竞争广播，不交 preimage 并将 `ClusterClock` 推进越过 `D`，待 A 广播并上链确认 | A 广播并确认的关闭交易与检查点 B 含目标 TLC 的完整承诺消息一致；A 收敛至 `Closed(UNCOOPERATIVE_LOCAL)`；发票有效期内仍为 `Open`、未被误标记为 `Paid` | 检查点 B 强关回退到旧承诺丢失 TLC，或未交 preimage 时误结发票 | P0 |
| `LSP-TIMEOUT-11` | - [x] 在同一通道先将长到期 `TLC-A`（hold invoice）推进至 `Received` 且不结算，再将短到期 `TLC-B` 停在检查点 B；推进 `ClusterClock` 越过 `TLC-B` 安全期限使其自然强关确认，再继续推进越过 `TLC-A` 发票到期时间 | 链上确认的承诺同时携带 `TLC-A` 与 `TLC-B`；强关后及 `TLC-A` 发票过期后，`TLC-A` 发票均保持 `Received`（不为 `Paid`），`TLC-B` 不为 `Paid`，通道本地余额与强关前一致 | 强关后未提供 preimage 的 hold invoice 被误改状态或错账 | P1 |
| `LSP-TIMEOUT-12` | - [x] 在检查点 B 保持纯透传 CKB 观测（不拦截、不伪造回复），对齐 `CheckChannels` 相位并推进越过 `D`，使 T 的关闭交易先进入真实 CKB 交易池、A 的竞争广播收到真实 `RBFRejected`，随后恢复挖块确认 T 关闭交易并观察恢复窗口 | T 的关闭交易上链确认且精确花费原注资；在 330 秒远端关闭扫描窗口内，败方 A 收敛为 `Closed(UNCOOPERATIVE_REMOTE)`（不含 `UNCOOPERATIVE_LOCAL`）、`shutdown_transaction_hash` 等于 T 的关闭交易且 `NoSignatureRequired`，连续 10 秒稳定且具备 Hosted A 归因日志 | 竞争强关中败方租户因 `RBFRejected` 永久卡死在 `ShuttingDown` 或错误标记本地强关 | P0 |
| `LSP-TIMEOUT-13` | - [x] 在检查点 A 由 A 赢下受控强关（T 的竞争广播被隔离），待 A 的关闭交易在 CKB 确认后观察公共节点 T 的通道状态 | 在 330 秒扫描窗口内，公共节点 T 收敛为 `Closed(UNCOOPERATIVE_REMOTE)`（不含 `UNCOOPERATIVE_LOCAL`）且 `shutdown_transaction_hash` 指向 A 的关闭交易；A 保持 `Closed(UNCOOPERATIVE_LOCAL)` | 租户本地强关确认后，公共 LSP 侧未能识别远端关闭而长期滞留 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 开通道外部注资与输入花费边界
  - 外部注资超时自动中止：LSP-TIMEOUT-01 [primary] -> SPEC-01
  - 中止后晚交外部注资被拒：LSP-TIMEOUT-02 [primary] -> SPEC-01
  - 按时提交未确认注资越过旧定时器仍保活：LSP-TIMEOUT-03 [primary] -> SPEC-01
  - 原注资输入被链上冲突花费后按深度中止：LSP-TIMEOUT-04 [primary] -> SPEC-02
  - 中止后重放原开通道签名被拒且状态稳定：LSP-TIMEOUT-05 [primary] -> SPEC-02
- 付款 TLC 签名安全期限保护与竞争强关收敛
  - 检查点 A/B 至 Received 夹具链路：LSP-TIMEOUT-06 [primary] -> SPEC-03
  - 越过 D 晚交签名不应用并触发强关：LSP-TIMEOUT-07 [primary] -> SPEC-03
  - 检查点 A 无签名自主保护与关闭后稳定：LSP-TIMEOUT-08 [primary] -> SPEC-03
  - 检查点 B 强关使用含目标 TLC 的承诺：LSP-TIMEOUT-10 [primary] -> SPEC-04
  - 强关且无 preimage 时 hold invoice 保持 Received：LSP-TIMEOUT-11 [primary] -> SPEC-04
  - 竞争强关败方 A 收到 RBFRejected 后收敛为远端关闭：LSP-TIMEOUT-12 [primary] -> SPEC-05
  - 竞争强关败方 T 在 A 确认后收敛为远端关闭：LSP-TIMEOUT-13 [primary] -> SPEC-05
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：外部注资超时与保活边界

- Condition: 私有外部注资开通道配置 60 秒外部注资超时与 180 秒总开通道超时。
- Expected: 未提交注资则在约 60 秒中止且拒绝晚交；在期限内提交的有效注资即使暂未出块也不被旧定时器误中止，出块后可正常完成开通。
- Observable: 双侧 `list_channels({"only_pending": True})`、`submit_signed_funding_tx` RPC 响应及 CKB UTXO / 交易状态。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

### SPEC-02：在途注资链上输入双花中止与重放防护

- Condition: 已完成初始承诺并提交有效外部注资，但原注资未入链且同一钱包输入被另一已确认交易花费。
- Expected: 输入存活时越过 180 秒仍不误中止；冲突花费达到 4 块追踪深度后自动中止并落盘 `FUNDING_ABORTED`，随后重放原开通道签名被明确拒绝且状态稳定。
- Observable: CKB 代理追踪轮询记录、`list_channels`、直连 `submit_channel_signature` 错误响应与订阅流快照。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

### SPEC-03：越过 TLC 签名安全期限后的拒绝与自主保护

- Condition: P→T→A 真实付款在检查点 A 或 B 扣住外部签名，节点墙钟推进越过 A–T 安全期限 `D`。
- Expected: 晚到签名不被应用；即便无任何签名提交，节点也自主广播当前已签承诺并在链上确认后收敛为 `Closed(UNCOOPERATIVE_LOCAL)` 且清除待签请求。
- Observable: `submit_channel_signature` 错误、CKB 代理观测到的承诺消息解码、`get_transaction`、`list_channels` 与 `get_channel_signing_status`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

### SPEC-04：检查点 B 含 TLC 承诺强关与无 preimage 终态

- Condition: 通道已签含目标 TLC 的承诺，强关期间不提供 preimage。
- Expected: 链上确认的关闭交易包含对应 TLC；未完成撤销的发票保持 `Open`，已 `Received` 的 hold invoice 在强关后及自身到期后仍保持 `Received` 且不改通道余额。
- Observable: 解码后的已确认承诺消息、SDK 完整签名记录、`get_invoice` 与 `list_channels`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

### SPEC-05：竞争强关双侧远端收敛

- Condition: A 与 T 双方均尝试强关同一通道，其中一方交易先确认上链，另一方广播失败或被隔离。
- Expected: 败方在远端关闭扫描窗口内识别真实链上关闭并收敛至 `Closed(UNCOOPERATIVE_REMOTE)`，指向赢家交易哈希并清除待签请求。
- Observable: CKB `send_transaction` 原始响应（含真实 `RBFRejected`）、索引器输入花费可见性、双侧 `list_channels` 与 `get_channel_signing_status`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: required

## 验证设计

- **纯黑盒与未修改 release FNN**：全套用例直接运行在 `FiberConfigPath.CURRENT_DEV` 未修改 release `fnn` 与 CKB `0.210.0` 上，钱包注资与冲突交易全部通过 `ckb-cli`（`sign_wallet_funding`）签名，不使用 `add_tlc` / `sign_external_funding_tx` 等 debug RPC 或 RocksDB 私有存储读取。
- **真实付款与 `ClusterClock`**：付款期限用例通过 P→T→A 真实 trampoline `send_payment` 建立 TLC，并借助 `ClusterClock` 推进节点与 SDK 墙钟至 A–T 的 `D = expiry - 2/3 * epoch_duration_ms`，使 A–T 触发安全期限而 P–T 仍保留充足余量。
- **零外部环境变量依赖**：代理诊断文件均写入方法级 `TemporaryDirectory`，无需任何 `LSP_*` 环境变量即可通过标准 `pytest` 独立执行。
