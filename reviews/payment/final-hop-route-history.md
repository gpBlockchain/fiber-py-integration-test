# 末跳错误路由记忆用例

## 导读

- **这个改动要做什么**：
  - `nervosnetwork/fiber#1752`：收款节点因最终 TLC 金额或到期时间错误拒绝支付时，在多跳路由中让付款节点记住真正送来该 TLC 的末跳通道，而不是误伤前一条上游通道。
  - `nervosnetwork/fiber#1884`（修复 `nervosnetwork/fiber#1883`）：进一步修复直连两节点或末跳收到收款方拒绝时，误将收款节点整体拉黑导致后续正常付款长时间报无路径的问题；同时加固托管 LSP 的失败分类与退避重试，避免去掉节点整体拉黑后确定性错误在托管通道里每秒循环重发。
- **行为变化**：
  - 改动前（含 `v0.11.0-rc2` 及之前版本）：三节点及更长路由的最终金额/到期不符会惩罚进入收款节点的末跳通道并保留上游通道，但双节点直连支付的最终金额/到期不符（以及其他未单独匹配的末跳错误）仍会将收款节点整体拉黑，导致健康且有余额的直连通道在无断连重连的情况下无法通过自动寻路发起任何新付款（含 `dry_run`），在 `fnn 0.10.1` 中持续数小时、在合入 `nervosnetwork/fiber#1889` 后至少持续 60 秒；多跳末跳收到未单独匹配的错误也会误伤收款节点的其他并行通道；托管 LSP 对未列入永久失败名单的错误会按固定 1 秒间隔不断重试。
  - 改动后（合入 `nervosnetwork/fiber#1884` 后的 `develop` / 后续 `v0.11.0` 发布版）：直连通道上的最终金额/到期不符及不可自愈的末跳错误直接终止本次付款且不拉黑通道或对端，后续 `dry_run` 与正常付款立即可用；末跳临时节点失败停止重试且不再拉黑对端或标记前段通道；直连与多跳的临时通道失败仅按拒绝金额惩罚该条通道、永久通道失败/通道禁用仅惩罚该条通道而不拉黑整个收款节点；多跳最终金额/到期不符保持 `nervosnetwork/fiber#1752` 行为；托管 LSP 对 20 类确定性错误立即向上游结算失败且不重试，对 5 类瞬态/可用性错误按 `1s → 2s → 4s → 8s → 16s → 32s → 60s` 封顶指数退避，并在对应租户通道重新上线时重置退避立即恢复投递。
  - 适用范围：作用于普通直连/多跳付款节点及启用托管 LSP 服务的节点；无持久化数据库 schema 变更。
- **最怕出什么问题**：
  - 直连金额或到期不符后，后续正常付款或 `dry_run` 仍因对端或通道被误拉黑而报 `no path found`；
  - 同一对端存在两条并行直连通道时，一条直连通道上的最终金额不符仍连带拉黑另一条已有历史记录的通道，或仅保留另一通道却把出错直连通道误拉黑；
  - 修复直连分支时破坏多跳末跳归因，导致上游通道被误伤或后续支付仍走失败末跳；
  - 托管 LSP 遇到确定性失败（如无效内层载荷）未立即向上游结算而陷入持续承诺更新循环，或瞬态失败在退避后无法在租户通道重新上线时即时重置恢复。
- **能测到什么**：
  - 本项目的真实构建 `release` `fnn` 节点加 CKB devnet 与公开 Python JSON-RPC 可端到端验证：三节点多跳最终金额/到期不符后的自动改道、直连最终金额/到期不符的终态与余额守恒、直连最终金额/到期不符后无需断连重连即可立刻 `dry_run` 并完成后续小额付款，以及双并行直连通道在已有路由历史前提下发生直连金额不符后两条通道均仍可被自动寻路立即使用；所有直连与多跳场景均在付款端与收款端双端独立核对通道状态、待结算 TLC、双端余额及发票状态。
  - 不能把显式指定路由支付本身当成自动寻路未被拉黑的证明，也不以 debug-only 字段或日志文本作为主判据。
- **测不到的**：
  - release RPC 不暴露内部路由历史条目与精确单次尝试（无重试）计数，属纯内部实现状态（无需向普通用户暴露）；上游单测已覆盖核心路径，本轮同步核查上游单测缺口并跟进补充。
  - 直连或多跳末跳由未修改收款节点返回临时通道失败、永久通道失败、通道禁用、临时节点失败、低于最小金额或 onion/转发类错误：公开付款请求在发送端本地会先拦截额度、最小金额与禁用状态，且未修改收款节点在末跳接收逻辑中结构性不会发出转发类/禁用类错误码；属纯内部路由历史映射规则，已核查 `nervosnetwork/fiber` 单测覆盖并跟进补充边界单测。
  - 托管 LSP 对全部 25 类错误码的穷举分类、向托管通道注入无效内层载荷立即向上游结算，以及指数退避、截止时间截断与租户通道重新上线重置退避的精确时间窗：依赖内部错误注入或暂停时钟验证，属纯内部调度与分类实现，已核查 `nervosnetwork/fiber` 内部测试并在缺口处（通道上线退避重置、截止时间截断）跟进补充上游单测。

依据：[nervosnetwork/fiber#1752](https://github.com/nervosnetwork/fiber/pull/1752)（base `21c4dfbdbd48ca3eac55332c9f1cc3e241b1582e`、head `06b21b03721e05733ef9cc9323cbffea8ab91101`）、[nervosnetwork/fiber#1883](https://github.com/nervosnetwork/fiber/issues/1883) 与 [nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884)（合并提交 `884469d70d27f18b79b683339bec542b5f81cd15`，父提交 `95f7a8025fe4b109ccf4d55b84c8400373695b29`），改动文件为 `crates/fiber-lib/src/fiber/history.rs`、`crates/fiber-lib/src/lsp/mod.rs`、`crates/fiber-lib/src/lsp/service.rs` 及其测试；未触发数据库 schema 变更。

## 需要你决定

- 无（既有 `FHP-01`–`FHP-03` 保持原 ID 与断言不变，新增 `FHP-04`–`FHP-06` 覆盖 `nervosnetwork/fiber#1884` 直连通道防误拉黑回归；因当前 `v0.11.0` 基线 `prepare.sh` 默认仍为 `v0.11.0-rc2` 尚未包含 `nervosnetwork/fiber#1884`，本批用例先以 Draft PR `[HOLD / nervosnetwork/fiber#1884]` 沉淀）。

## 用例

公共约定：每个场景使用独立 `FiberTest` 环境与真实构建的 `release` `fnn`（CKB `>= v0.209.0` devnet），所有被测通道均为公开通道（`public: true`）并等待 `ChannelReady` 及 graph 同步完成。金额使用 Shannon（`1 CKB = 100_000_000 Shannon`）。多跳拓扑为付款 A → 中继 B → 收款 C（A-B 一条零费率通道，B-C 两条并行零费率通道 BC1/BC2），先用 `build_router` 确认 BC1/BC2 均可路由，再用 `send_payment_with_router` 固定 BC1 制造一次最终错误；等待它终态 `Failed`、错误 TLC 进入 `RemoveAckConfirmed` 且未结算余额归零后，用新 hash 发起自动 `send_payment` 并以 A-B/BC1/BC2 余额变动判定是否经 BC2。直连场景（`FHP-03`–`FHP-06`）中，错误支付与续付之间严禁调用 `disconnect_peer` 或重启节点，且每次结算/失败清零后均在付款端与收款端双端独立核对 `list_channels` 的状态、未结算 TLC 与 `local_balance`/`remote_balance` 守恒；错误付款的收款 invoice 保持 `Open`，续付使用新 `payment_preimage` 创建普通 invoice 且收款端进入 `Paid`。通用轮询超时上限 120 秒；每条用例耗时约 30–60 秒（不含编译）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `FHP-01` | - [x] C 建立金额 2 CKB 的非 MPP invoice；A 不传 invoice 文本，仅用其 payment hash 与 1 CKB 金额手动指定 A-B-BC1 后发送；失败 TLC 清零后 A 用新 hash 自动发送 1 CKB keysend（约 45–60 秒） | 首笔在 C 处报 `FinalIncorrectTlcAmount`、invoice 仍 `Open` 且无结算余额变化；后续 keysend 成功，A-B 与 BC2 余额沿支付方向各变 1 CKB、BC1 不变 | 把 A-B 误记为失败导致唯一上游路径不可用，或继续复用 BC1 | P0 |
| `FHP-02` | - [x] C 建立 `final_expiry_delta` 为上限 14 天的 1 CKB 非 MPP invoice；A 不传 invoice 文本，以 1 CKB、该 hash 和默认较短最终到期手动指定 A-B-BC1；失败 TLC 清零后 A 用新 hash 自动发送 1 CKB keysend（约 45–60 秒） | 首笔在 C 处报 `FinalIncorrectExpiryDelta`、invoice 仍 `Open` 且无结算余额变化；后续 keysend 成功，A-B 与 BC2 余额沿支付方向各变 1 CKB、BC1 不变 | 到期时间错误仍错误惩罚 A-B，或两个错误码只修复其一 | P0 |
| `FHP-03` | - [x] 在两条独立直连通道中，两个付款方分别用普通 `send_payment` 构造低于 invoice 金额的支付，以及以 48 小时 `tlc_expiry_limit` 支付 14 天到期 invoice 的支付，观察支付结束与通道状态（约 30–45 秒） | 分别返回 `FinalIncorrectTlcAmount`、`FinalIncorrectExpiryDelta`，两笔错误支付均进入终态 `Failed`，invoice 保持 `Open` 且无结算余额变化；两条直连通道保持 `ChannelReady` | 直连最终错误未正常终止或异常影响通道就绪状态与余额 | P1 |
| `FHP-04` | - [x] 直连就绪公开通道 A-B（出账余额 343 CKB）中，B 创建 1 CKB 非 MPP invoice；A 不传 invoice 文本，用自动 `send_payment` 仅传目标公钥、hash 和 0.5 CKB 触发失败；待双端 TLC 清零后不断连重连，对 B 新建的 0.1 CKB 普通 invoice 依次执行 `send_payment(dry_run=True)` 与真实 `send_payment`（约 30–45 秒） | 首笔在 A 侧终态 `Failed` 且报错含 `FinalIncorrectTlcAmount`，B 侧 1 CKB invoice 保持 `Open`，A/B 双端通道均 `ChannelReady`、无未结算 TLC 且余额不变；随后 A 侧 `dry_run` 立即返回路由，0.1 CKB 付款在 A 侧立即 `Success`、B 侧新 invoice 变为 `Paid`，A/B 双端 `local_balance` 与 `remote_balance` 均精确转移 0.1 CKB | `nervosnetwork/fiber#1883` 回归：直连金额不符误将对端节点拉黑，导致后续正常付款与 `dry_run` 报 `no path found` | P0 |
| `FHP-05` | - [x] 直连就绪公开通道 A-B（出账余额 343 CKB）中，B 创建 `final_expiry_delta` 为 14 天的 1 CKB 非 MPP invoice；A 不传 invoice 文本，设 `tlc_expiry_limit` 为 48 小时用自动 `send_payment` 支付 1 CKB；待双端 TLC 清零后不断连重连，对 B 新建的 0.1 CKB 普通 invoice 依次执行 `send_payment(dry_run=True)` 与真实 `send_payment`（约 30–45 秒） | 首笔在 A 侧终态 `Failed` 且报错含 `FinalIncorrectExpiryDelta`，B 侧 1 CKB invoice 保持 `Open`，A/B 双端通道均 `ChannelReady`、无未结算 TLC 且余额不变；随后 A 侧 `dry_run` 立即返回路由，0.1 CKB 付款在 A 侧立即 `Success`、B 侧新 invoice 变为 `Paid`，A/B 双端 `local_balance` 与 `remote_balance` 均精确转移 0.1 CKB | 只修复直连金额不符而遗漏直连最终到期时间不符导致对端被拉黑 | P0 |
| `FHP-06` | - [x] A 与 B 间建立非对称出账余额的两条公开直连通道 AB1（20 CKB）与 AB2（2 CKB），先经 AB2 成功支付 0.1 CKB 使其写入路由历史；B 创建 6 CKB 非 MPP invoice，A 用自动 `send_payment` 付 5 CKB（仅 AB1 可承载）触发金额不符并等双端 TLC 清零；随后不断连重连，先用自动 `dry_run` 与付款付 B 新建的 3 CKB 普通 invoice（仅 AB1 可承载），再在 A 侧 `update_channel(AB1, enabled=False)` 后用自动 `dry_run` 与付款付 B 新建的 0.1 CKB 普通 invoice（仅 AB2 可承载）（约 45–60 秒） | 5 CKB 错误支付在 A 侧报 `FinalIncorrectTlcAmount`、B 侧 6 CKB invoice 保持 `Open` 且 A/B 双端 AB1/AB2 余额无变化；随后 3 CKB 自动 `dry_run` 与付款立即经 AB1 成功（A/B 双端 AB1 精确变动 3 CKB、AB2 不变、B 侧 invoice `Paid`）；A 侧禁用 AB1 后 B 侧仍见两条通道 `ChannelReady`，0.1 CKB 自动 `dry_run` 与付款立即经 AB2 成功（A/B 双端 AB2 精确变动 0.1 CKB、AB1 不变、B 侧 invoice `Paid`） | 直连末跳拒绝仍误拉黑出错直连通道 AB1，或连带拉黑已有历史记录的对端并行通道 AB2 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 收款节点报告最终 TLC 错误，路由至少三节点（`len > 2`）
  - 金额不足，惩罚末跳通道并保护上游通道：`FHP-01` [primary] -> `SPEC-01`
  - 最终到期不足，惩罚末跳通道并保护上游通道：`FHP-02` [primary] -> `SPEC-01`
  - [not_applicable] — 不符合用例偏好（纯内部实现，已按 `nervosnetwork/fiber-py-integration-test#172` 分流至上游单测跟进）：未修改收款节点在末跳接收逻辑中结构性不会发出 `TemporaryChannelFailure`、`PermanentChannelFailure`、`ChannelDisabled`、`AmountBelowMinimum` 或转发类 onion 错误，且上游通道成功金额属内部历史字段；由 `nervosnetwork/fiber` Rust 单元测试覆盖并补充兄弟通道预写历史断言（对应 `SPEC-03`）。
- 只有两节点的直连路由（`len == 2`）
  - 最终金额与到期不足保持失败终态与通道就绪：`FHP-03` [primary] -> `SPEC-02`
  - 最终金额不足不惩罚直连通道，后续 `dry_run` 与小额续付立即可用：`FHP-04` [primary] -> `SPEC-02`
  - 最终到期不足不惩罚直连通道，后续 `dry_run` 与小额续付立即可用：`FHP-05` [primary] -> `SPEC-02`
  - 双并行直连通道已有路由历史时，一条通道金额不足不连带拉黑出错通道或兄弟通道：`FHP-06` [primary] -> `SPEC-02`
  - [not_applicable] — 不符合用例偏好（纯内部实现，已按 `nervosnetwork/fiber-py-integration-test#172` 分流至上游单测跟进）：直连末跳精确单次尝试计数不通过 release RPC 暴露；直连末跳由对端返回 `TemporaryChannelFailure`、`PermanentChannelFailure`、`ChannelDisabled`、`TemporaryNodeFailure`、`AmountBelowMinimum` 或畸形 onion 错误会被发送方本地前置校验拦截或无法经公开参数构造；由 `nervosnetwork/fiber` Rust 单元/进程内测试覆盖并补充 `>= refused_amount` 阻塞及兄弟通道保护边界单测（对应 `SPEC-03`）。
- 托管 LSP 投递失败分类与指数退避重试
  - [not_applicable] — 不符合用例偏好（纯内部实现，已按 `nervosnetwork/fiber-py-integration-test#172` 分流至上游单测跟进）：托管 LSP 对全部 25 个 `TlcErrorCode` 的穷举分类、向托管通道注入 `InvalidOnionPayload` 验证立即向上游结算、以及指数退避（含截止时间截断与租户通道上线重置退避）依赖内部命令注入或暂停时钟验证；由 `nervosnetwork/fiber` Rust 单元测试与进程内 LSP 集成测试覆盖并补充通道上线退避重置与截止时间截断单测（对应 `SPEC-04`、`SPEC-05`）。
- [unanalysed] — 历史记忆跨重启持久化及 30 分钟衰减曲线未在 `nervosnetwork/fiber#1752` / `nervosnetwork/fiber#1884` 修改；若扩展范围，需审查存储加载与衰减实现后再设计。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：多跳最终金额/到期错误归因到末跳通道
- Condition: 经至少一条中继通道到达收款节点（`len > 2`）；收款节点返回 `FinalIncorrectTlcAmount` 或 `FinalIncorrectExpiryDelta`。
- Expected: 进入收款节点的末跳通道被双向标记为失败（`amount = 0`），之前的上游通道记为成功且保留可用，不调用 `fail_node` 拉黑收款节点；之后的自动选路可避开失败末跳，改用另一条并行末跳通道。
- Observable: 手动路由失败的错误码与 invoice 状态；新自动支付的终态、A-B/BC1/BC2 通道余额；base/head 对照。
- Basis: [nervosnetwork/fiber#1752](https://github.com/nervosnetwork/fiber/pull/1752)、[nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884) 及 `crates/fiber-lib/src/fiber/history.rs:306-318`
- Source: explicit
- Testing: required

### SPEC-02：直连最终金额/到期错误立即终止且不惩罚通道或对端节点
- Condition: 付款节点与收款节点直接相连（`len == 2`），收款节点返回 `FinalIncorrectTlcAmount` 或 `FinalIncorrectExpiryDelta`。
- Expected: 该次支付进入终态 `Failed`（不重试），通道保持 `ChannelReady` 且双端无结算余额变化；不在 `PaymentHistory` 中标记对端节点失败或惩罚该直连通道及对端的其他并行通道。随后的自动 `dry_run` 与真实付款（无需断开重连或等待冷却）均立即成功。
- Observable: 付款端首笔终态与错误码、收款端首张 invoice 状态（`Open`）、双端通道状态与余额不变；后续付款端自动 `dry_run` 路由成功与新付款 `Success`、收款端新 invoice `Paid` 及双端精确余额变动。
- Basis: [nervosnetwork/fiber#1883](https://github.com/nervosnetwork/fiber/issues/1883)、[nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884) 及 `crates/fiber-lib/src/fiber/history.rs:306-311`
- Source: explicit
- Testing: required

### SPEC-03：其余末跳错误穷举匹配且永不对收款节点调用 `fail_node`
- Condition: 路由末跳（`index == len - 1`）返回非最终金额/到期类的其他任意 `TlcErrorCode` 变体。
- Expected: 所有变体均不设置 `fail_node`；`TemporaryNodeFailure` / `ExpiryTooSoon` / `ExpiryTooFar` 停止重试且不写入通道失败或上游成功记忆；`TemporaryChannelFailure` 仅对末跳通道正向按拒绝金额做 `fail_pair_balanced`（`len > 2` 时前段通道记成功）且允许重试；`PermanentChannelFailure` / `ChannelDisabled` 仅对末跳通道双向以 `amount = 0` 做 `fail_pair`（`len > 2` 时前段成功）且允许重试；`AmountBelowMinimum` 与 onion/转发类错误在直连（`len == 2`）停止重试且不惩罚通道，在多跳（`len > 2`）分别做 `fail_pair_balanced`（正向拒绝金额）或 `fail_pair`（双向 `amount = 0`）并记前段成功。
- Observable: `InternalResult` 的 `need_retry`、`fail_node`、`pairs` 及应用到 `PaymentHistory` 后各通道/金额的 `eval_probability`（上游 Rust 单元层）。
- Basis: [nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884) 及 `crates/fiber-lib/src/fiber/history.rs:82-116, 326-370`
- Source: explicit
- Testing: not_tested — 纯内部路由历史映射，不符合黑盒公开 RPC 用例偏好，由 `nervosnetwork/fiber` Rust 单元测试覆盖并跟进补充边界单测

### SPEC-04：托管 LSP 对全部 25 个 `TlcErrorCode` 穷举分类并立即结算确定性失败
- Condition: 启用托管 LSP 服务的节点缓冲了租户的 trampoline 投递，下游投递失败并返回某一 `TlcErrorCode`。
- Expected: 20 类对不可变缓冲投递无法自愈的确定性错误立即返回 `SettleUpstream`，向上游失败结算且 `attempt_count == 1`、不进入重试循环，同时租户直连通道对后续无关正常付款保持可用；5 类瞬态/可用性错误（`TemporaryNodeFailure`、`TemporaryChannelFailure`、`PermanentChannelFailure`、`ChannelDisabled`、`UnknownNextPeer`）返回 `RetryDelivery` 并将投递维持 `Deferred`。
- Observable: `is_permanent_hosted_payment_failure` 穷举断言、上游支付终态 `Failed`、托管投递状态 `Failed` 与 `attempt_count == 1`、后续无关付款 `Success`（上游 Rust 单元与进程内 LSP 集成测试层）。
- Basis: [nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884) 及 `crates/fiber-lib/src/lsp/mod.rs:2-36`
- Source: explicit
- Testing: not_tested — 纯内部错误码分类与托管通道错误注入，不符合黑盒公开 RPC 用例偏好，由 `nervosnetwork/fiber` Rust 单元与进程内 LSP 测试覆盖

### SPEC-05：托管 LSP 延期投递采用封顶指数退避并在上线/终态时清理状态
- Condition: 托管投递进入 `Deferred` 并调用重试调度，或随后收到通道上线、结算、过期或终态事件。
- Expected: 连续重试间隔按 `min(1000 * 2^min(n, 6), 60000)` 毫秒递增（`1s → 2s → 4s → 8s → 16s → 32s → 60s`），且不超过距 `buffer_deadline` 的剩余时间（剩余时间为 `0` 时立即清理重试状态并触发过期）；并发到达的临时派发失败与 `PaymentOutcomeReady` 合并到单一活动定时器且不重复递增退避计数；当且仅当收到 `TenantChannelOnline` 且待投递记录满足 `delivery.private_channel_id == channel_id || delivery.can_reselect_channel()`（即 `Deferred && attempt_count == 0`）时，取消旧定时器、重置退避计数并立即发送 `ResumeDelivery`（不匹配的通道上线且 `attempt_count >= 1` 时不重置）；进入终态、上游结算或过期路径时清空重试定时器与退避计数。
- Observable: `delivery_retry_delay_ms` 边界值、暂停时钟下各时间窗派发计数、通道上线重置后再次临时失败按 `1s` 重试及截止时间截断行为（上游 Rust 单元与服务测试层）。
- Basis: [nervosnetwork/fiber#1884](https://github.com/nervosnetwork/fiber/pull/1884) 及 `crates/fiber-lib/src/lsp/service.rs:34-43, 628-653, 1213-1222`、`crates/fiber-lib/src/lsp/delivery.rs:170-173`
- Source: explicit
- Testing: not_tested — 纯内部定时调度与暂停时钟验证，不符合黑盒公开 RPC 用例偏好，由 `nervosnetwork/fiber` Rust 单元与服务测试覆盖并跟进补充退避重置与截止时间截断单测

## 验证设计

- **独立预期**：
  - 双端金额与余额守恒：`FHP-03`–`FHP-06` 的错误支付清零后，付款端与收款端 `list_channels` 的 `local_balance` 与 `remote_balance` 变动均必须严格为 `0`；后续直连支付（无中继手续费）完成后，付款端 `local_balance` 精确减少支付额、`remote_balance` 精确增加支付额，收款端 `local_balance` 精确增加支付额、`remote_balance` 精确减少支付额，且收款端新 invoice 进入 `Paid`、失败 invoice 保持 `Open`。`FHP-01`/`FHP-02` 在三节点零费率拓扑下期望第二笔自动 keysend 使 A-B 与 BC2 各转移 1 CKB、BC1 变动 `0`。
  - 错误界限构造：金额不符通过“收款方创建大于实付额的非 MPP invoice，付款方不传 invoice 文本仅传 hash 与较小金额”构造；到期不符通过“收款方创建 `final_expiry_delta = 14天` 的非 MPP invoice，付款方不传 invoice 文本且以 `tlc_expiry_limit = 48小时`（直连）或默认较短到期（多跳）”构造，保证拒绝源自收款端末跳校验而非付款端参数校验。
  - 双并行直连通道无历史绕过设计（`FHP-06`）：先经 AB2 完成一笔 0.1 CKB 成功支付以把 AB2 写入 A 的路由历史（避免未入历史的兄弟通道在存在 `fail_node` 缺陷时产生假绿）；随后以超过 AB2 余额的 5 CKB 自动 `send_payment` 触发 AB1 金额不符；再以超过 AB2 余额的 3 CKB 自动 `dry_run` + 自动 `send_payment` 验证 AB1 未被自动寻路拉黑（不采用会绕过 `PaymentHistory` 的显式 `send_payment_with_router`）；最后在 A 侧禁用 AB1 并确认 B 侧视图通道仍就绪后，以 0.1 CKB 自动 `dry_run` + 自动 `send_payment` 验证已入历史的 AB2 也未被 `fail_node` 连带拉黑。
- **实际入口与观察**：
  - 运行真实 CKB devnet（`>= v0.209.0`）与 `release` 构型 `fnn`，仅经公开 JSON-RPC（`open_channel`、`update_channel`、`list_channels`、`new_invoice`、`build_router`、`send_payment`、`send_payment_with_router`、`get_payment`、`get_invoice`）驱动并在双端读取新鲜状态与通道余额；不调用 `disconnect_peer` 或重启，不依赖 debug-only `routers`。
- **证明边界**：
  - 黑盒层证明真实 `release` `fnn` 在公开 RPC 下的失败终态、自动寻路立即可用性、双并行通道隔离、双端余额守恒与多跳回归不退化，不宣称直接读取了内部 `PaymentHistory` map 或精确单次尝试计数；后者与 `SPEC-03`–`SPEC-05` 由上游 `nervosnetwork/fiber` Rust 单元与进程内测试覆盖。

## 历史执行证据

- `nervosnetwork/fiber#1752`（`FHP-01`–`FHP-03`）执行证据已归档于 [nervosnetwork/acceptance-internal#1717](https://github.com/nervosnetwork/acceptance-internal/issues/1717#issuecomment-7151698493)。
- `nervosnetwork/fiber#1884`（`FHP-01`–`FHP-06` 及上游红绿对照）执行证据同步于 [nervosnetwork/acceptance-internal#1846](https://github.com/nervosnetwork/acceptance-internal/issues/1846)。
