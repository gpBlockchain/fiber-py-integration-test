# Gossip 活跃同步待处理队列终态清理用例

## 导读

- **这个改动要做什么**：节点通过活跃同步（active sync）从对端拉取网络路由图公告时，如果某条通道公告因链上节点（CKB RPC）瞬态故障暂时无法校验，会被放进本地内存待处理队列等待重试。改动确保：当后续活跃同步重试或另一对端提交同一公告并得出终态结论（已过期关闭或非法公告）时，立即把该对端的待处理条目清掉，不再留到下一次定时维护巡检里重复查链或对同一无效公告二次惩罚对端。
- **行为变化**：改动前 → 活跃同步收到已在待处理队列中的消息（同对端重试或另有一对端已暂存同一消息）并判定为“已过期通道公告”或“非法消息”时，会跳过待处理队列清理；下一次定时存储维护周期（生产默认 20 秒）会再次对该消息发起 CKB 链上查询，并且对非法消息再记一次 `+100` 违规分（在封禁阈值高于 100 时会误触发封禁断连，默认阈值下也会延长封禁期并放大冗余 RPC）。改动后 → 无论消息是首次入队还是已在待处理队列中，只要活跃同步校验达到终态（成功、已过期或非法），都会立即清掉当前对端的待处理条目；仅在链上查询仍报错需延迟校验时继续保留待处理状态。作用于包含 `nervosnetwork/fiber#1925`（合并提交 `9a90ca408c07f0c9520ccec7b9bb6e28bc352285`）的 `develop` 及后续发布版本；其中非法消息二次惩罚自 `nervosnetwork/fiber#1505` 起已存在于旧版本，已过期通道公告重复查链自 `nervosnetwork/fiber#1828` 起存在于 `develop`。
- **最怕出什么问题**：活跃同步重试定案为已过期或非法后，定时维护周期仍然重复查链；单条非法公告因二次记分在自定义封禁阈值（如 `150`）下把诚实或仅犯一次错的对端直接封禁断连；多对端共享同一待处理公告并分别结算后仍有残留查链；或者改为无条件清理后误删仍在等待链上恢复的待定公告，导致合法通道丢同步或游标跳过。
- **能测到什么**：在本地 CKB devnet 上使用未修改的 `release` 构型 `fnn`、公开 RPC、公开 YAML 配置（`gossip_store_maintenance_interval_ms`、`gossip_policy.ban.threshold`）及位于被测节点与 CKB 之间的 `CkbRpcProxy`，按目标 `outpoint` 与 `funding_tx_hash` 精确过滤计数并做双端 `list_peers` / `graph_nodes` / `graph_channels` 核对，可稳定复现旧版本失败、新版本通过的 4 个端到端场景（单对端过期重试、单对端非法重试不二次封禁、双对端共享过期公告重试、持续故障保持待定与恢复入图）。
- **测不到的**：
  - 双对端共享待定非法公告且先到对端不再重试（验证后到对端仅罚 1 次、先到对端在巡检罚 1 次）：黑盒难以无竞态地锁住两对端交错时序且无需向用户暴露内部待处理队列接口，归属上游 `nervosnetwork/fiber#1925` Rust 单元测试补充。
  - 滞留的非法通道更新（缺依赖入队后等通道公告落库再活跃同步重试）、被动广播入队后与活跃同步交错的非法节点公告、同批次重复 `[CA, CA]`：正常节点不会伪造无效签名消息，属纯内部实现回归，归属上游 Rust 单元测试补充。
  - 直接断言内存 `MaliciousPeerFound` 事件次数严格等于 `1`（而非通过 `ban.threshold=150` 间接证明）：属内部 actor 消息计数，无需新增用户 RPC，归属上游 Rust 单元测试补充。
  - 既有残余优化项（先到对端不重试时已过期公告在下轮巡检仍多查 1 次链、有效公告抢先落库后重试未即清待处理条目、单轮巡检内 `recheck_complete` 对待定公告查链 2 次）及单对端 2000 条待处理配额上限压测：非本 PR 引入且单条 0 泄漏不变量已等价覆盖配额回归风险，不纳入本批黑盒回归。
  - 滚动升级混跑与旧数据目录启动：本 PR 仅改动纯内存队列清理，无 P2P/RPC/存储格式变更，现有混合版本套件已覆盖通用互通。

依据：[nervosnetwork/fiber#1925](https://github.com/nervosnetwork/fiber/pull/1925)（修复 [nervosnetwork/fiber#1866](https://github.com/nervosnetwork/fiber/issues/1866)，合入提交 `9a90ca408c07f0c9520ccec7b9bb6e28bc352285`，基线 `6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4`，关联验收单 [nervosnetwork/acceptance-internal#1912](https://github.com/nervosnetwork/acceptance-internal/issues/1912)）；独立 B 评审：未执行（按 owner 确认自主推进，待 PR review 复核）。

## 需要你决定

- 无（独立 B 评审未执行，待 PR review 人工复核；上游 `nervosnetwork/fiber#1925` Rust 单测补充项仅记录供后续确认，未向上游发评论）。

## 用例

公共约定：
- **拓扑与角色**：基于 `SharedFiberTest` 复用类级 CKB devnet（`v0.210.0`）与 `fiber1`、`fiber2` 两个直连 CKB 的诚实节点；每条用例新建独立公开通道（150 CKB）并启动独立的被测同步节点 `fiber3`（单调递增端口与独立数据目录，通过 `CkbRpcProxy` 接入 CKB），用例结束在 `finally` 中停机并关闭代理，确保各用例可单跑、换序运行且零状态串用。
- **配置与定时器**：仅面向 `release` 构型 `fnn`（`DEFERRED_SYNC_CURSOR_RETRY_DELAY = 500ms`、`ACTIVE_SYNC_FAILURE_RETRY_DELAY = 10s`）；被测节点通过公开配置 `gossip_store_maintenance_interval_ms` 设为 `5000ms`–`10000ms`（低于 `10s` 或配合主动断连避开再次活跃同步，同时足以让 `500ms` 重试在首个维护周期前完成），`GOSSIP-PEND-02` 通过公开配置 `gossip_policy.ban.threshold = 150`、`duration_ms = 600000` 将“单次违规（100 < 150）”与“二次违规（200 >= 150）”转化为确定的外部断连/重连信号。
- **同步屏障与观测**：所有屏障来自 `CkbRpcProxy` 按目标 `channel_outpoint`（`get_live_cell`）和 `funding_tx_hash`（`get_transaction`）精准过滤的请求事件，以及公开 RPC（`list_peers` 双端互查、`graph_nodes`、`graph_channels`），不读取被测节点私有状态或植入钩子；等待循环统一使用 `time.monotonic()` 设上限。
- **映射文件与预估耗时**：映射代码位于 `test_cases/fiber/devnet/graph_channels/test_active_sync_pending_cleanup.py`，全套 4 条用例预计总耗时约 **2–2.5 分钟**（单条约 25–45 秒）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `GOSSIP-PEND-01` | - [x] `fiber1` 与 `fiber2` 开通 150 CKB 公开通道 `C1` 并协作关闭至链上确认（资金 cell 已花费）；新建 `fiber3`（`gossip_store_maintenance_interval_ms=6000`，经 `CkbRpcProxy` 接入 CKB）连接 `fiber1`，代理拦截对 `C1` 的首次 `get_live_cell` 返回 RPC 错误，随后自动放行让 500ms 活跃同步重试定案为过期通道并完成同步，再等待一个完整存储维护周期（8s，用例预计约 30s） | 活跃同步恢复后 `fiber3` 的 `graph_nodes` 收录 `fiber1` 且 `graph_channels` 不收录已关闭的 `C1`，双端 `list_peers` 保持连接；清零代理记录后等待完整维护周期期间，`CkbRpcProxy` 对 `C1` 的 `get_live_cell` 与 `get_transaction` 调用次数均为 `0` | 活跃同步重试命中 `Duplicate` 并定案 `StaleChannelAnnouncement` 后泄漏待处理条目，导致后续维护周期重复发起冗余 CKB RPC | P0 |
| `GOSSIP-PEND-02` | - [x] `fiber1` 与 `fiber2` 开通 150 CKB 公开通道 `C2` 并保持活跃；新建 `fiber3`（`gossip_store_maintenance_interval_ms=5000`，`gossip_policy.ban.threshold=150`，`duration_ms=600000`，经 `CkbRpcProxy` 接入 CKB）连接 `fiber1`；代理对 `C2` 首次 `get_live_cell` 返回 RPC 错误，随后对 `C2` 返回 `get_live_cell=unknown` 且 `get_transaction=unknown` 使 500ms 活跃同步重试拒绝 `C2`；确认首轮未封禁后立即由 `fiber3` 断开 `fiber1` 并等待一个完整维护周期（7s），再恢复代理正常转发并由 `fiber3` 重新连接 `fiber1`（用例预计约 35s） | 首轮重试拒绝后 `fiber3` 与 `fiber1` 双端 `list_peers` 仍保持连接（仅 1 次违规 100 < 150）；断开后完整维护周期内 `CkbRpcProxy` 对 `C2` 的 `get_live_cell` 与 `get_transaction` 调用次数均为 `0`；恢复代理并重连后，双端 `list_peers` 稳定保持连接（未被误封禁断开）且 `fiber3` 的 `graph_channels` 正常收录 `C2` | 活跃同步重试命中 `Duplicate` 并定案非法公告后泄漏待处理条目，导致维护周期二次校验触发二次惩罚（200 >= 150）误封禁对端或延长封禁期 | P0 |
| `GOSSIP-PEND-03` | - [x] `fiber1` 与 `fiber2` 开通 150 CKB 公开通道 `C3` 并协作关闭至链上确认（双方 gossip store 均保留 `C3` 公告）；新建 `fiber3`（`gossip_store_maintenance_interval_ms=10000`，活跃同步目标数 `2`，经 `CkbRpcProxy` 接入 CKB）在代理阻断 `C3` 的 `get_live_cell` 时连接 `fiber1`，待代理观测到首次错误后立即断开 `fiber1` 使 `C3` 留在 `fiber1` 待处理集合中，随即恢复代理转发并连接 `fiber2` 完成 `InsertedDuplicate` 定案，再在首个维护周期前重连 `fiber1` 完成其定案，最后等待一个完整维护周期（12s，用例预计约 45s） | `fiber2` 与 `fiber1` 均在 `fiber3` 上完成活跃同步（`graph_nodes` 收录 `fiber1` 与 `fiber2`、`graph_channels` 不收录已关闭的 `C3`、双端 `list_peers` 保持连接）；清零代理记录后等待完整维护周期期间，`CkbRpcProxy` 对 `C3` 的 `get_live_cell` 与 `get_transaction` 调用次数均为 `0` | 多对端共享同一待处理公告命中 `InsertedDuplicate` 并定案后泄漏后到对端的待处理条目，导致维护周期重复查链 | P1 |
| `GOSSIP-PEND-04` | - [x] `fiber1` 与 `fiber2` 开通 150 CKB 公开通道 `C4` 并保持活跃；新建 `fiber3`（`gossip_store_maintenance_interval_ms=6000`，经 `CkbRpcProxy` 接入 CKB）连接 `fiber1`，代理持续对 `C4` 的 `get_live_cell` 返回 RPC 错误直至观测到至少 3 次失败重试，随后恢复代理正常转发（用例预计约 25s） | 持续故障期间 `fiber3` 的 `graph_channels` 不收录 `C4`，且 `fiber3` 与 `fiber1` 双端 `list_peers` 保持连接（不误封禁）；恢复代理后 `fiber3` 在 20s 内将 `C4` 正常收录至 `graph_channels` | 无条件移除待处理条目误伤 `DeferredChannelAnnouncementVerification` 分支，导致瞬态链故障下的合法公告丢失或游标跳过 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- Gossip 活跃同步待处理队列终态清理（`nervosnetwork/fiber#1925`）
  - 正向与持续故障恢复
    - CKB RPC 持续失败覆盖多次活跃同步重试保持 Pending，恢复为 Live 后正常入图：GOSSIP-PEND-04 [primary] -> SPEC-04
  - 负向：单对端 `Duplicate` 重试终态清理
    - 已关闭通道公告经瞬态故障后重试定案为 Stale，维护周期零冗余查链：GOSSIP-PEND-01 [primary] -> SPEC-01
    - 未知交易公告经瞬态故障后重试定案为 Invalid，维护周期零冗余查链且 `ban.threshold=150` 下不二次记分误封禁：GOSSIP-PEND-02 [primary] -> SPEC-02
  - 并发与多对端共享（`InsertedDuplicate`）
    - 双对端共享待定 Stale 公告，`fiber2` 命中 `InsertedDuplicate` 定案且 `fiber1` 重试定案后，维护周期零冗余查链：GOSSIP-PEND-03 [primary] -> SPEC-03
    - 双对端共享待定 Invalid 公告且 `peer1` 不重试（`peer2` 仅罚 1 次、`peer1` 巡检罚 1 次）：[not_applicable] — 不符合用例偏好：黑盒难以稳定构造无竞态的跨 peer 交错且属内部队列计分逻辑，归属上游 `nervosnetwork/fiber#1925` Rust 单元测试补充
    - 双对端共享待定 Stale 公告且 `peer1` 不重试的既有残余查链（R1）：[not_applicable] — 属旧版本既有低优先级优化项，非本 PR 变更范围，不阻塞本 PR
  - 边界与跨路径交错
    - 非法 `ChannelUpdate` 滞留后重试、被动 `SaveMessages` 与活跃同步交错非法 `NodeAnnouncement`、同批重复 `[CA, CA]`：[not_applicable] — 不符合用例偏好：需伪造非法签名消息且属纯内部路径，归属上游 `nervosnetwork/fiber#1925` Rust 单元测试补充（SPEC-05）
    - 单对端 `MAX_PENDING_GOSSIP_MESSAGES_PER_PEER=2000` 配额压测：[not_applicable] — 黑盒构造 2000 条独立已关闭通道耗时过高，已由单条零泄漏不变量与源码配额审计等价保证
  - 新旧版本兼容
    - 滚动升级混跑与旧数据目录升级：[not_applicable] — 本 PR 仅改动纯内存队列清理，无 P2P/RPC/存储 schema 变更（SPEC-06）
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：活跃同步单对端重试定案 Stale 后立即移除待处理条目
- Condition: 活跃同步收到的 `ChannelAnnouncement` 先因 CKB RPC 瞬态错误进入 `messages_to_be_saved[peer]` 并返回 `Pending`，随后 CKB 恢复且目标 funding cell 已花费，同一对端在 500ms 活跃同步重试中命中 `Duplicate` 并定案为 `StaleChannelAnnouncement`。
- Expected: 节点推进同步游标、忽略过期通道且不惩罚对端，同时立即从 `messages_to_be_saved[peer]` 移除该公告，后续存储维护巡检不再对该 outpoint 发起冗余 CKB RPC。
- Observable: `fiber3` `graph_nodes` 收录 `fiber1`、`graph_channels` 不含已关闭通道、双端 `list_peers` 保持连接；清零代理记录后完整维护周期内对目标 outpoint 的 `get_live_cell` 与 `get_transaction` 调用均为 `0`。
- Basis: [nervosnetwork/fiber#1925](https://github.com/nervosnetwork/fiber/pull/1925)、[nervosnetwork/fiber#1866](https://github.com/nervosnetwork/fiber/issues/1866)、`crates/fiber-lib/src/fiber/gossip.rs:2982-3005`（`9a90ca40`）。
- Source: explicit
- Testing: required

### SPEC-02：活跃同步单对端重试定案 Invalid 后立即移除待处理条目且不二次惩罚
- Condition: 活跃同步收到的 `ChannelAnnouncement` 先因 CKB RPC 瞬态错误滞留 `messages_to_be_saved[peer]`，随后 500ms 重试时链上查询返回未知交易导致定案 `InvalidParameter`，被测节点配置 `gossip_policy.ban.threshold = 150`（单次违规 +100 < 150，二次违规 +200 >= 150）。
- Expected: 节点在重试定案时仅记录 1 次 `InvalidBroadcastMessage` 违规并立即移除 `messages_to_be_saved[peer]` 中的该条目；后续存储维护周期不再重查该 outpoint，也不再追加第 2 次违规分，不会误触发封禁。
- Observable: 首轮重试拒绝后双端 `list_peers` 仍保持连接；断开后等待完整维护周期期间代理记录的目标 `get_live_cell`/`get_transaction` 为 `0`；恢复正常 CKB 代理并重连后双端 `list_peers` 持续保持连接且 `graph_channels` 正常收录该通道。
- Basis: [nervosnetwork/fiber#1925](https://github.com/nervosnetwork/fiber/pull/1925)、[nervosnetwork/fiber#1866](https://github.com/nervosnetwork/fiber/issues/1866)、`crates/fiber-lib/src/fiber/gossip.rs:3019-3043` 与 `gossip_policy.rs:219-227`（`9a90ca40`）。
- Source: explicit
- Testing: required

### SPEC-03：多对端共享待定公告（`InsertedDuplicate`）定案后立即移除各对端条目
- Condition: `fiber1` 先将已关闭通道公告滞留在 `messages_to_be_saved[fiber1]`（并在 `fiber2` 定案前断开以确保 `fiber1` 副本仍在队列），CKB 恢复后 `fiber2` 通过活跃同步提交同一公告命中 `InsertedDuplicate` 并定案 `StaleChannelAnnouncement`，随后 `fiber1` 重连并在首个维护周期前完成 `Duplicate` 定案。
- Expected: `fiber2` 与 `fiber1` 各自在活跃同步定案后立即移除本对端待处理条目，后续维护周期不再对该 outpoint 发起冗余 CKB RPC。
- Observable: `fiber3` `graph_nodes` 收录 `fiber1` 与 `fiber2`、`graph_channels` 不含已关闭通道；清零代理记录后完整维护周期内目标 `get_live_cell` 与 `get_transaction` 均为 `0`。
- Basis: [nervosnetwork/fiber#1925](https://github.com/nervosnetwork/fiber/pull/1925)、[nervosnetwork/fiber#1866](https://github.com/nervosnetwork/fiber/issues/1866)、`crates/fiber-lib/src/fiber/gossip.rs:2849-2867, 2982-3005`（`9a90ca40`）。
- Source: explicit
- Testing: required

### SPEC-04：持续 CKB RPC 故障期间保留待处理状态并在恢复后正常入图
- Condition: `fiber1` 与 `fiber2` 存在有效活跃公开通道，被测节点 `fiber3` 活跃同步该公告期间 CKB `get_live_cell` 持续返回 RPC 错误，覆盖至少 3 次 500ms 活跃同步重试，随后 CKB 恢复正常。
- Expected: `DeferredChannelAnnouncementVerification` 分支保持待处理条目不误删、不提前推进游标、不惩罚对端；CKB 恢复后通道公告正常通过校验并写入路由图。
- Observable: 故障期间 `graph_channels` 不含目标通道且双端 `list_peers` 保持连接；代理恢复后 20s 内 `graph_channels` 收录目标通道。
- Basis: `crates/fiber-lib/src/fiber/gossip.rs:3006-3018`（`9a90ca40`）。
- Source: explicit
- Testing: required

### SPEC-05：非 CA 消息类型与跨路径交错的终态待处理清理
- Condition: 非法 `ChannelUpdate` 缺依赖入队后等 CA 落库再经活跃同步重试、非法 `NodeAnnouncement` 经被动 `SaveMessages` 入队后在 `Tick` 前经活跃同步命中 `Duplicate`、或同批重复 `[CA, CA]` 在活跃同步定案。
- Expected: 终态时无条件移除当前对端待处理条目，避免下轮巡检触发二次惩罚。
- Observable: 上游 Rust 单元测试断言 `messages_to_be_saved` 清理且 `MaliciousPeerFound` 次数为 `1`。
- Basis: [nervosnetwork/fiber#1925](https://github.com/nervosnetwork/fiber/pull/1925) 对 `save_active_sync_messages` 全消息类型移除 `is_inserted` 守卫（`gossip.rs:2777-3043`）及 Phase 1 Rust Base/Head 探测实证。
- Source: explicit
- Testing: not_tested — 需构造无效签名消息且属内部路径，归属上游 `nervosnetwork/fiber#1925` Rust 单元测试补充

### SPEC-06：新旧版本节点混跑与数据目录升级兼容
- Condition: 不含本 PR 的旧节点与含本 PR 的新节点在滚动升级期互通，或旧数据目录升级到新二进制。
- Expected: P2P 线协议、RPC 与存储格式完全不变，双方正常互通且旧数据目录平滑启动。
- Observable: 双端 `list_peers` 与 `graph_nodes`/`graph_channels` 正常同步。
- Basis: `nervosnetwork/fiber#1925` 仅改动纯内存集合 `messages_to_be_saved` 清理分支，无协议或存储格式变更。
- Source: explicit
- Testing: not_tested — 无协议与存储变更，现有混合版本套件及 `GOSSIP-PEND-01..04` 已覆盖核心互通行为

## 验证设计

- **独立预期（Oracle）**：
  - 链上状态与 CKB RPC 流量：直接查询真实 CKB RPC 核对 funding cell 为 `live` 或 `unknown`，并在 `CkbRpcProxy` 上按目标 `(tx_hash, index)` 精准记录和过滤 `get_live_cell` / `get_transaction` 调用（不依赖被测节点内部计数器）。
  - 封禁与连通性：以公开配置 `gossip_policy.ban.threshold = 150` 作为精确门限，通过 `list_peers` 双端互查与重连后是否被立即断开，独立证明违规次数为 `1`（100 < 150）而非 `2`（200 >= 150）。
  - 图同步结果：通过公开 RPC `graph_nodes` 与 `graph_channels` 独立核对通道是否按预期忽略（已关闭）或收录（有效）。
- **实际入口与观察**：通过真实 `open_channel`、`shutdown_channel`、`connect_peer`、`disconnect_peer` 触发活跃同步，经 `CkbRpcProxy` 注入瞬态 JSON-RPC 错误或合成 `unknown` 响应，再经完整 `gossip_store_maintenance_interval_ms` 维护周期观察代理流量、双端 `list_peers` 及路由图变化。
- **证明边界**：真实构建的未修改 `release` `fnn` 节点 + 本地 CKB `v0.210.0` devnet；在不含 `nervosnetwork/fiber#1925` 的基线二进制（`6867d81a`）上，`GOSSIP-PEND-01`、`02`、`03` 必须确定性失败，`GOSSIP-PEND-04` 通过；在含修复的 `9a90ca40` 上，全部 4 条连续两轮全绿通过。
