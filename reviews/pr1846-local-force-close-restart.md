# 本端强制关闭通道后重启确认恢复用例

## 导读

- **这个改动要做什么**：当用户对一条通道发起强制关闭后，在关闭交易尚未被链上确认之前节点重启，节点在重新启动后能够继续追踪自己这笔关闭交易的链上确认，或者在本地甚至还没来得及记录“正在等待关闭确认”的极端情况下由周期性链上检查（约每 5 分钟）识别出自己的关闭交易，最终把通道正确标记为“已由本端非协作关闭”，并准确记录对应的关闭交易哈希。
- **行为变化**：改动前 → 节点发起强制关闭后若在交易确认前停机，离线期间交易即使已经上链并完成确认（甚至已被对端惩罚交易消费），重启后通道也会长期卡在“关闭中、等待承诺交易确认”，关闭交易哈希为空；且如果本地数据停留在通道就绪状态，周期性检查也只认对端发起的强制关闭而不认本端发起的强制关闭。改动后 → 重启时若通道仍在等待本端强制关闭确认，节点会立刻重新挂接只读确认追踪（不主动重复广播），等交易在出块后再积累满 4 个区块确认后立即转为已关闭、标记为本端非协作关闭并等待链上结算，同时写入本端承诺交易哈希；若是已完成签名交换、尚未被强关覆盖的纯协作关闭，重启后不会误当成本端强关追踪；若本地回退到通道就绪状态但链上已确认本端强关交易，约 5 分钟一次的周期性关闭检查也会识别并走满 4 确认后关闭通道。该变化作用于包含此修复的真实节点版本（上游开发分支及之后的发布版本）；不含此修复的 `v0.11.0-rc2` 会复现卡住现象。
- **最怕出什么问题**：重启后仍卡在关闭中无法收口；未满 4 个确认就提前关闭通道；重启时违背“不主动重播”原则而擅自重新广播交易；交易从交易池掉出后节点异常或无法通过再次发起强关恢复；把正常的纯协作关闭误当成本端强关；先发起协作关闭再改用强关覆盖后，重启仍被误当成协作关闭而漏掉追踪；旧承诺已被对端惩罚交易花掉时，关闭交易哈希被误记成惩罚交易或丢失；或者本地是通道就绪快照时，约 5 分钟的周期性兜底检查无法把通道收口。
- **能测到什么**：按项目黑盒长期回归边界，在本地 CKB devnet 上使用未修改的真实节点、公开 RPC 与 P2P 接口、独占的只读 CKB RPC 代理以及运维操作（停矿/精确控块、停启、清交易池、数据目录备份与恢复），可端到端覆盖：主路径重启恢复与 3/4 确认门限及二次重启持久化、仍在交易池与掉出交易池不主动重播及再次强关恢复、纯协作关闭与先协作关闭再强关对照、对端惩罚交易在离线期间上链后的哈希归属与精确余额对账，以及从通道就绪备份经约 5 分钟周期性检查兜底关闭。所有场景均独立核对操作方与对端各自的可观察状态及链上事实。
- **测不到的**：
  - 通道执行器异常退出或恢复失败（无活跃执行器）时离线强关标记“被强关覆盖”的防御性兜底分支：正常断连不会移除执行器，黑盒无法稳定构造，应由上游 Rust 进程内测试覆盖。
  - 判定是否等待本端强关确认的其余纯内部字段子组合（例如对端回复为空、关闭交易为空等）：属纯内存谓词逻辑，由上游 Rust 单元测试覆盖即可，黑盒层无新增独立行为。
  - 外部出资提前确认后在等待交易签名阶段强关、且恰好在广播后落盘前崩溃的窗口：需依赖无公开屏障的精确崩溃时序，且当前上游周期性检查本身尚未覆盖该状态（记录为上游已知缝隙）。
  - 周期性检查看到交易已上链后恰好遭遇链重组或瞬态链 RPC 报错从而触发重播：需注入精确的重组/瞬态错误竞争窗口，更适合由上游 Rust 单元测试覆盖。
  - 本地为更新后的通道就绪数据库（新状态），而链上是旧备份广播的被撤销本端承诺且已被惩罚消费的情况：属独立的上游已知问题排查范围，由上游最小复现单独跟进，不纳入本批回归。
  - 强关后等待相对时间锁到期再完成全部链上余额领取的后续流程：主路径用例仅验证再次重启后已关闭状态与关闭交易哈希持久化；完整时间锁到期结算已由仓库既有强关结算套件覆盖，本批仅在惩罚交易场景精确核对惩罚方与作弊方链上余额。

依据：[nervosnetwork/fiber#1846](https://github.com/nervosnetwork/fiber/pull/1846)（修复 [#1845](https://github.com/nervosnetwork/fiber/issues/1845)，merge commit `b417b1dcd20cb7d3d56fb2976505ac7f3df0a07a`，已包含于 `develop` `ee646fd5` / `c859956fd207`）；下文 `channel.rs`、`network.rs` 等 Fiber 源码行号均锚定于 `b417b1dc`（后续 `#1861` 使 `develop` `c859956fd207` 中 `channel.rs` 后续行号 `+2`）。本批自动化已基于未修改的干净 `develop` `c859956fd207`（fork Linux release CI `run 50216532678`）、`ee646fd`（本地 debug）以及本轮本地 macOS arm64 release 构建（`e03cdb0`，基于 `b417b1dc` 叠加 `#1851` 提交，未改 `channel.rs`/`network.rs`，改动了 `in_flight_ckb_tx_actor.rs`/`watchtower/actor.rs`/`ckb/actor.rs`；干净 `develop` `c859956fd207` 基线已由 `run 50216532678` 覆盖）与 CKB `0.202.0` 实测（`v0.11.0-rc2` 尚无本地现成二进制，未在本机跑反假阳性对照，源码确认其不含 `#1846` 预期失败）。

## 需要你决定

- 无未决阻塞项（本批用例范围、修复方案与直接执行已由维护者明确授权）。
- **契约备注（`LFCR-02` 掉出交易池场景）**：上游 `fiber#1846` 在重启恢复时刻意以无交易体的只读追踪方式注册，因此当未确认承诺在停机期间从交易池掉出（变为 `unknown`）时，节点重启后**不会**自动重播，通道会停留在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`，需由用户再次调用 `shutdown_channel(force=true)` 或外部广播后才能恢复。本批按此已明确契约验收，若后续产品决定改为自动重播，需先更新 `SPEC-02` 与 `LFCR-02` 预期。
- **契约校准备注（`LFCR-03` 协作关闭与覆盖重启）**：源码 `channel.rs:5674`（`MaintainChannelTlcs` 按 `CHECK_CHANNELS_INTERVAL` 调用 `progress_close_v2`；该常量在 `network.rs:279-283` 中 `debug_assertions` 下为 **`3s`**、**`release` 下为 `60s`**，行号均锚定 `b417b1dc`）显示，纯协作关闭重启后不会追踪或广播本端 commitment（`is_waiting_local_force_close_confirmation` 为 `false`），但既有 `progress_close_v2` 会在首个 `CHECK_CHANNELS_INTERVAL` 周期恢复广播并追踪 `coop_tx` 本身，满 4 确认后直接收口为 `Closed / {"COOPERATIVE"}`。`LFCR-03` 据此严格断言：初始 `10s` 内若出现任何 `send_transaction` / `get_transaction` 均严格属于 `coop_tx`（立即拦截误追踪本端 commitment）；随后在单调 `90s` 内等待 `coop_tx` 重播并校验全部 `send_transaction` 严格等于 `coop_tx`（零 `COMMIT_LOCK_CODE_HASH` 交易）且 `get_transaction` 集合精确等于 `{coop_tx}`；双端等待 `Closed / {"COOPERATIVE"}` 超时为 `120s`（覆盖 release `60s` 周期 + `4s` 追踪轮询，仍严格小于 `300s` `CheckChannelsShutdown`）。在被 `force=True` 覆盖的正例中，由重启后单调 `60s` 内（在重启 `peer_coop` 之前）转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}` 证明 `superseded_by_force_close = true` 已持久化并被 `is_waiting_local_force_close_confirmation`（Path 1）识别；同期断言 `send_transaction == []` 仅确认重启至关闭窗口内无意外广播，不单独证明 Path 1 不主动重播（`sup_commit_tx` 重启前已 `Committed`，该性质由 `LFCR-02` 在 `pending`/`unknown` 态下证明），也不单独证明 `superseded_by_force_close` 抑制了 `progress_close_v2` 重播 `sup_coop_tx`（`ch_sup` 在 `~0–1s` 即转 `Closed`，早于 release `60s` 周期，且 `sup_coop_tx` 可能处于 `recent_reject`；`channel.rs:12264` 属既有逻辑）。

## 用例

公共约定：
- **拓扑与角色**：本地独立 CKB devnet（专用端口 `19114/19125`），测试类内使用单调递增端口偏移，且均由发起方（`initiator*`）主动外连对端（`peer*`）；`LFCR-03a` 与 `LFCR-04` 停双端时均先停 `initiator*` 再停 `peer*`，避免监听端口进入 `TIME_WAIT`；`LFCR-03b` 须保留 `initiator_coop` 在线以发起 `force=True`，故仍先停 `peer_coop` 并依赖重启前本地 P2P 端口可绑定检查（`_wait_local_port_bindable`）消化 `TIME_WAIT`，避免 Linux 下 `tentacle 0.7.8` 未开启 `SO_REUSEADDR` 导致的 `AddrInUse` 启动崩溃。所有节点均为未修改的 `CURRENT_DEV`（`download/fiber/current/fnn`），使用全新非矿工账户出资，消除出块奖励对链上余额核对的干扰。仅 `LFCR-04` 的 `peer_rev` 单独设置 `fiber_watchtower_check_interval_seconds: 5`（仅加速 `WatchtowerActor` 扫描撤销交易，不影响硬编码 `300s` 的 `CheckChannelsShutdown`）。
- **独占代理与控块**：所有用例在通道开通至双端 `ChannelReady` 后立即停止后台 `ckb miner` 并等待其进程退出；所有待测交易通过 `pool_spend(ckb, outpoint)` 校验实际消费原 funding cell，并在停机前后断言 `tx_status in ("pending", "proposed")`；强关承诺额外校验含 `COMMIT_LOCK_CODE_HASH` 输出且去 `cell_deps` 后的哈希等于强关前 `latest_commitment_transaction_hash`。`LFCR-02` 与 `LFCR-03` 的 `initiator` 经独占 `CkbRpcProxy` 接入 CKB，用于记录 `send_transaction` 与 `get_transaction` 调用。
- **轮询与耗时预算**：所有等待循环均基于 `time.monotonic()`，查询客户端使用 `try_count=1, timeout=10` 防止默认重试放大挂死；`fiber.start()` 显式传 `timeout=90`。确认数判据为 `tip >= commit_block + 4`（以 `get_transaction` / `get_header` 取得的实际出块高度为准）。为控制 CI 总耗时，`LFCR-01` 与 `LFCR-03` 共享一轮 `~300s` `CheckChannelsShutdown` 窗口，`LFCR-04` 与 `LFCR-05` 共享一轮 `~300s` 窗口（各用例使用独立节点对与账户，无状态串用）。全文件 3 个测试方法（5 条用例）在 release 构建下预计总耗时约 **17–18 分钟**（fork Linux release CI `run 50216532678` 实测 `~17m51s`，含 `setup_class` `~17m55s`；调整停机顺序后本地 macOS arm64 release 实测 `1051.10s` / `17m31s`，其中 `LFCR-02` `76.80s`、`LFCR-01+03` `554.40s`、`LFCR-04+05` `402.03s`；含 `LFCR-03` 两次 release `CHECK_CHANNELS_INTERVAL=60s` 等待，不含编译时间；若使用本地未优化 debug 构建，单次节点启动 `scrypt`/RocksDB 解密约额外耗时 35–50 秒，总耗时约 30–35 分钟）。在不含 `#1846` 的 `v0.11.0-rc2` 上，`LFCR-01` 预期在重启后 60s 内无法转为 `Closed` 而失败。
- **测试文件与边界**：映射代码位于 `test_cases/fiber/devnet/shutdown_channel/test_local_force_close_restart.py`（保留本评审文件名 `reviews/pr1846-local-force-close-restart.md` 以不破坏引用）。`LFCR-04` 仅覆盖从同一份 `K` 备份重启（对应 Issue #1845），不覆盖新库 `N`。`LFCR-01` 仅验证一次二次重启后 `Closed` 状态持久化，不推进 `commitment_delay_epoch` 完整结算。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LFCR-01` | - [x] `initiator_main` 与 `peer_main` 开通 `1000/1000 CKB` 公开通道并停矿；`initiator_main` 强关入池后停机（前后确认 `pending/proposed` 且 `shutdown_transaction_hash is None`）；离线挖至 `commit_block + 3` 后重启观察 `>= 10s`，再挖 1 块至 `commit_block + 4`，并在关闭后再重启 `initiator_main` 一次（与 `LFCR-03` 共享 `~300s` 窗口，release 预计合计 9–10 分钟） | **我方（`initiator_main`）**：停机前 `ShuttingDown / {WAITING_COMMITMENT_CONFIRMATION}` 且 `shutdown_transaction_hash is None`；`commit_block + 3` 下 `>= 10s` 保持该状态且 hash 仍 `None`；`commit_block + 4` 后单调 `60s` 内转为 `Closed`，`state_flags` 精确等于 `{"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == main_commit_tx`（匹配去 deps 承诺哈希），`include_closed=False` 不再返回；二次重启后上述 `Closed` 状态与 hash 持久化。**对端（`peer_main`）**：单调 `420s` 内经 `CheckChannelsShutdown` 转为 `Closed`，`state_flags` 精确等于 `{"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == main_commit_tx`，`include_closed=False` 不再返回 | 强关未确认时重启后长期卡在 `ShuttingDown`；未满 4 确认提前关闭；Path 1 退化为 300s 慢路径；关闭 hash 序列化为空串/全零或双端不一致 | P0 |
| `LFCR-02` | - [x] `initiator`（经独占 `CkbRpcProxy`）与 `peer` 开通两条 `1000/0 CKB` 公开通道并停矿。子场景 A：强关入池后停机，重启后观察 `>= 10s` 再挖至 `commit_block + 4`；子场景 B：强关入池后停机，调用 `clear_tx_pool()` 使交易变为 `None/unknown`，重启后观察 `>= 10s`，再重新调用 `shutdown_channel(force=True)` 并挖至 `commit_block + 4`（预计 1–2 分钟） | **我方（`initiator`）**：子场景 A 重启后 `>= 10s` 内 `send_transaction == 0`、`get_transaction(commit_tx_a) >= 2` 且保持 `ShuttingDown / {WAITING_COMMITMENT_CONFIRMATION}`，挖至 `+4` 后单调 `60s` 内转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`（`hash == commit_tx_a`）；子场景 B 重启后 `>= 10s` 内 `send_transaction == 0`、`get_transaction(commit_tx_b) >= 2`、交易仍 `None/unknown`、保持 `ShuttingDown`，再次 `force=True` 后 `send_transaction >= 1` 且重播同一 `commit_tx_b`，挖至 `+4` 后单调 `60s` 内同样收口为 `Closed`（`hash == commit_tx_b`）；两通道 `include_closed=False` 均省略。**对端（`peer`）**：子场景 B 交易掉出期间原 funding 链上仍 `live` 且 `peer` 保持 `ChannelReady`；两通道上链后 `peer` 在未到周期前保持 `ChannelReady`（若到周期则须为 `Closed / {"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}` 且 hash 匹配），不误报 `COOPERATIVE` 或 `UNCOOPERATIVE_LOCAL` | 重启时违背只读追踪而主动重播已提交交易；仍在交易池的承诺不被持续追踪；从交易池掉出后误关闭或再次 `force=True` 无法升级 tracer 重播 | P0 |
| `LFCR-03` | - [x] `initiator_coop`（经独占 `CkbRpcProxy`）与 `peer_coop` 开通两条 `1000/0 CKB` 公开通道 `ch_coop`、`ch_sup` 并停矿。负例：双方协作关闭 `ch_coop` 至 `WAITING_COMMITMENT_CONFIRMATION`（`coop_tx` 不含 commitment lock），先停 `initiator_coop` 再停 `peer_coop`，重启 `initiator_coop` 先观察 `>= 10s`，再等待 `progress_close_v2` 重播 `coop_tx`（单调 `90s`，覆盖 release `60s` / debug `3s`），挖 `coop_tx` 至 `+4`；正例：重启 `peer_coop` 完成 `ch_sup` 协作关闭至双方均达 `WAITING_COMMITMENT_CONFIRMATION`，停 `peer_coop` 清池后由 `initiator_coop` 调用 `force=True` 覆盖，停机离线挖 `sup_commit_tx` 至 `+4` 后先重启 `initiator_coop`，完成其关闭与代理校验后再重启 `peer_coop`（与 `LFCR-01` 共享 `~300s` 窗口） | **我方（`initiator_coop`）**：负例重启后初始 `10s` 保持 `ShuttingDown / {WAITING_COMMITMENT_CONFIRMATION}`，期间若已有任何 `send_transaction` / `get_transaction` 均严格属于 `coop_tx`（零 `COMMIT_LOCK_CODE_HASH` 交易）；单调 `90s` 内捕获既有协作关闭恢复发出的 `send_transaction`，全部严格等于 `coop_tx` 且 `get_transaction` 精确等于 `{coop_tx}`（未误追踪本端 commitment）；`coop_tx` 满 `+4` 后单调 `120s` 内（`< 300s`）转为 `Closed / {"COOPERATIVE"}`（`hash == coop_tx`，不误转 `UNCOOPERATIVE_LOCAL`）。正例 `sup_commit_tx != sup_coop_tx`、含 commitment lock 且匹配去 deps 承诺哈希，先重启 `initiator_coop` 后单调 `60s` 内（扣除 RPC 就绪等待、在重启 `peer_coop` 之前）`ch_sup` 转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`（`hash == sup_commit_tx`，证实 `superseded_by_force_close = true` 已持久化并被 Path 1 识别），且该窗口内 `send_transaction == []`（仅确认无意外广播，不单独证明 Path 1 不重播或抑制 `progress_close_v2` 重播 `sup_coop_tx`，前者由 `LFCR-02` 证明，后者属既有逻辑且通道早于 release `60s` 周期关闭）。**对端（`peer_coop`）**：重启后单调 `120s` 内（`< 300s`）`ch_coop` 转为 `Closed / {"COOPERATIVE"}`（`hash == coop_tx`）；正例随后重启经共享周期性检查（单调 `420s`）后 `ch_sup` 转为 `Closed / {"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}`（`hash == sup_commit_tx`）；双方已关闭通道在 `include_closed=False` 中均省略 | 纯协作关闭重启后被误当成本端强关追踪或广播/误标 `UNCOOPERATIVE_LOCAL`；先协作关闭再强关后未持久化覆盖标记导致重启漏掉 Path 1 追踪 | P1 |
| `LFCR-04` | - [x] `initiator_rev` 与 `peer_rev`（设 `fiber_watchtower_check_interval_seconds=5`）开通 `1000/1000 CKB` 公开通道；备份 `initiator_rev` 为状态 `K`，发送 `200 CKB` keysend 推进至 `N > K` 后停矿并记录双方链上余额；停双端恢复 `K` 并孤立启动 `initiator_rev` 强关广播旧承诺 `tx_K`，停机（前后确认 `pending/proposed`）；离线挖 `tx_K` 至 `>= +4` 后启动 `peer_rev` 等待惩罚交易 `rev_tx` 消费 `tx_K:0` 并挖块确认；最后孤立重启 `initiator_rev`（`K` 的 pending-close 目录）（与 `LFCR-05` 共享 `~300s` 窗口，预计合计 6–7 分钟） | **我方（`initiator_rev`）**：重启后单调 `60s` 内转为 `Closed`，`state_flags` 精确等于 `{"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`，且 **`shutdown_transaction_hash == tx_K` 且 `!= rev_tx`**，`include_closed=False` 不再返回；链上余额净增 `0`。**对端（`peer_rev`）**：`rev_tx` 全部输出归属 `peer_rev` 锁脚本，链上余额净增精确等于 `rev_funding_cap - fee_k - fee_rev`（精确到 Shannon，且 `fee_k > 0, fee_rev > 0`）；单调 `420s` 内转为 `Closed`，`state_flags` 精确等于 `{"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == tx_K` 且 `!= rev_tx`，`include_closed=False` 不再返回 | Issue #1845 真实撤销路径下重启卡住、关闭交易哈希被误写为 `rev_tx`、或对端未能收齐扣除两笔矿工费后的惩罚资金 | P0 |
| `LFCR-05` | - [x] `initiator_p2` 与 `peer_p2` 开通 `1000/1000 CKB` 公开通道并停矿；停双端备份 `initiator_p2` 为 `ChannelReady` 快照，孤立启动 `initiator_p2` 强关广播 `tx_local` 入池后停机（前后确认 `pending/proposed`），再将 `initiator_p2` 目录恢复为 `ChannelReady` 快照；离线挖 `tx_local` 至 `>= commit_block + 4`；保持 `peer_p2` 离线隔离，孤立重启 `initiator_p2`（与 `LFCR-04` 共享 `~300s` 窗口） | **我方（`initiator_p2`）**：重启后 `list_peers` 为空；初期 `>= 15s` 保持 `ChannelReady`（证实 Path 1 未触发）；单调 `420s` 内经 `CheckChannelsShutdown` 转为 `Closed`，`state_flags` 精确等于 `{"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == tx_local`，`include_closed=False` 不再返回。**对端（`peer_p2`）**：本用例刻意保持 `peer_p2` 离线以防重连干扰，链上核对 `p2_funding` 已被 `tx_local` 消费（`get_live_cell` 为 `unknown`）且 `tx_local` 已满 4 确认可供 `peer_p2` 独立退出（对端自身 `CheckChannelsShutdown` 路径由 `LFCR-01` 独立覆盖） | Path 2 未识别本端 commitment lock 或状态迁移未放开 `close_by_us=true`，导致未落盘 `ShuttingDown` 崩溃后通道永久卡在 `ChannelReady` | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 本端强制关闭通道后重启确认恢复
  - Path 1：本地已落盘 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)` 重启
    - 离线已上链：确认门限 `commit_block + 3`（保持等待）与 `commit_block + 4`（60s 内收口）+ 二次重启持久化 + 对端 300s 收口：LFCR-01 [primary] -> SPEC-01, SPEC-05
    - 重启时仍在 mempool：不主动重播，持续追踪，挖至 `+4` 后收口：LFCR-02 [primary] -> SPEC-01, SPEC-02
    - 重启前从 mempool 掉出（`unknown`）：不主动重播，再次 `force=True` 升级 tracer 重播同一承诺后收口：LFCR-02 [ref] -> SPEC-02
    - 离线期间已被对端 revocation 交易消费（同一 `K` 备份重启，Issue #1845）：关闭哈希仍为 `tx_K`（非 `rev_tx`）且精确核对惩罚余额：LFCR-04 [primary] -> SPEC-01, SPEC-05, SPEC-06
  - 协作关闭区分与强关覆盖
    - 纯协作关闭已完成签名交换（未 superseded）后重启：不追踪/不广播本端 commitment，仅由既有恢复路径广播并追踪 `coop_tx` 至 `COOPERATIVE`：LFCR-03 [primary] -> SPEC-03
    - 先协作关闭完成签名交换（`remote_response` 已落盘），再 `force=True` 覆盖并重启：恢复 Path 1 追踪并转 `UNCOOPERATIVE_LOCAL`：LFCR-03 [ref] -> SPEC-03, SPEC-01
    - 离线无活跃 `ChannelActor` 分支（`network.rs:9502-9504`）设置 `superseded_by_force_close = true`：[not_applicable] — 不符合用例偏好：正常断连不移除 `ChannelActor`，重启会为持久化通道重建 actor，黑盒无法稳定构造，应由上游 Rust 进程内测试覆盖
    - `is_waiting_local_force_close_confirmation` 其余纯谓词子组合（`remote_response=None`、`transaction=None`、`ChannelReady`）：[not_applicable] — 仅属纯内部状态谓词组合，无新增黑盒外部行为，应由上游 Rust 单元测试覆盖
  - Path 2：周期性关闭检查（`CheckChannelsShutdown` ~300s）兜底
    - 本地为 `ChannelReady` 备份且链上已有本端 commitment，隔离对端重启：初期保持 `ChannelReady`，经 300s 检查 + 4 确认转 `Closed / UNCOOPERATIVE_LOCAL`：LFCR-05 [primary] -> SPEC-04
    - `AwaitingTxSignatures` 外部出资提前确认后强关未落盘崩溃窗口：[not_applicable] — 不符合用例偏好：需无公开屏障的精确崩溃时序，且当前上游 `CheckChannelsShutdown` / `update_close_transaction_confirmed` 尚未覆盖该状态（上游已知缝隙）
    - `CheckChannelsShutdown` 见 `Committed` 后发生重组或瞬态 RPC 报错触发 `send_tx` 重播：[not_applicable] — 不符合用例偏好：需注入精确的重组/瞬态错误竞争窗口，更适合上游 Rust 单元测试覆盖
  - 范围外与既有覆盖边界
    - 新库 `ChannelReady`（状态 `N`）遇旧备份被撤销承诺（`K < N`）且已被 revocation 消费：[not_applicable] — 属独立上游已知隐患排查范围，由上游最小复现单独跟进，不纳入本批回归
    - 强关后等待 `commitment_delay_epoch` 到期完成全部链上结算：[not_applicable] — 既有强关结算套件（`test_v2_claim_recovery.py`、`test_force_await_channel.py`）已覆盖；本批在主路径用例验证重启持久化，在撤销路径用例验证撤销惩罚余额守恒
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：Path 1 重启恢复只读追踪与 4 确认门限
- Condition: 通道本地状态为 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)` 且属于本端强制关闭（非未被覆盖的已完成签名协作关闭）；节点在承诺交易确认前停机，随后重启。
- Expected: 节点在恢复离线通道时立即重新注册只读确认追踪器（`confirmations = 4`，默认轮询间隔 `4000ms`）；在 `tip < commit_block + 4` 时保持 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)` 且不写入 `shutdown_transaction_hash`；当 `tip >= commit_block + 4` 时立即发出关闭确认事件，将通道转为 `Closed(UNCOOPERATIVE_LOCAL | WAITING_ONCHAIN_SETTLEMENT)`，记录 `shutdown_transaction_hash` 为本端承诺交易哈希，并在后续重启中保持该状态。
- Observable: `list_channels(include_closed=true)` 在 `commit_block + 3` 下持续 `>= 10s` 为 `ShuttingDown / {WAITING_COMMITMENT_CONFIRMATION}` 且 `shutdown_transaction_hash is None`；在 `commit_block + 4` 后单调 `60s` 内变为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}` 且 `shutdown_transaction_hash == commitment_tx`；`list_channels(include_closed=false)` 不再返回该通道；二次重启后不变。
- Basis: [Fiber PR #1846](https://github.com/nervosnetwork/fiber/pull/1846) diff（行号锚定 `b417b1dc`：`crates/fiber-lib/src/fiber/network.rs:153, 9825-9862`、`crates/fiber-lib/src/ckb/tx_tracing_actor.rs:236, 361-366`、`crates/fiber-lib/src/fiber/channel.rs:10761-10805`）。
- Source: explicit
- Testing: required

### SPEC-02：重启只读追踪不主动重播，掉出交易池后可再次强关恢复
- Condition: 通道满足 `SPEC-01` 前提，重启时本端承诺交易仍处于 mempool（`pending`/`proposed`），或已在离线期间从 mempool 掉出（`unknown`）。
- Expected: 恢复出的追踪器不携带交易体、不启动重播定时器，因此不会主动调用 CKB `send_transaction`；仍在 mempool 时会持续轮询并在上链满 4 确认后关闭；从 mempool 掉出时保持 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)` 直到用户再次调用 `shutdown_channel(force=true)` 升级已有追踪器并广播交易。
- Observable: 独占 `CkbRpcProxy` 在重启后 `>= 10s` 窗口内 `send_transaction` 计数为 `0`，且 `get_transaction(commitment_tx) >= 2`（仍在 mempool 与掉出交易池子场景均校验，确认 tracer 已挂接轮询）；掉出场景再次调用 `shutdown_channel(force=true)` 后 `send_transaction >= 1`、同一 `commitment_tx` 重新入池，挖至 `commit_block + 4` 后单调 `60s` 内转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`。
- Basis: [Fiber PR #1846](https://github.com/nervosnetwork/fiber/pull/1846) 第二提交 `2272daf0`（`network.rs:9080-9146, 9841`、`in_flight_ckb_tx_actor.rs:75, 175-196, 299-303`、`channel.rs:2355-2412`）。
- Source: explicit
- Testing: required

### SPEC-03：区分纯协作关闭与被强关覆盖的协作关闭
- Condition: 通道已完成协作关闭签名交换（`transaction.is_some()` 且 `remote_response.is_some()`），进入 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)`；随后（a）直接重启，或（b）先由 `shutdown_channel(force=true)` 覆盖（置 `superseded_by_force_close = true` 并落盘）后再重启。
- Expected: 情况（a）不满足本端强关等待条件，重启时不通过 `trace_tx` 追踪也不广播本端承诺交易；既有 `MaintainChannelTlcs` 按 `CHECK_CHANNELS_INTERVAL`（`network.rs:279-283`，debug `3s` / release `60s`）调用 `progress_close_v2` 恢复广播并追踪 `coop_tx` 本身，待其满 4 确认后直接转为 `Closed(COOPERATIVE)`（不误转为 `UNCOOPERATIVE_LOCAL`）。情况（b）满足本端强关等待条件（`superseded_by_force_close = true` 已持久化并被 `is_waiting_local_force_close_confirmation` 识别），重启后按 `SPEC-01` 恢复只读追踪本端承诺交易并转为 `Closed(UNCOOPERATIVE_LOCAL | WAITING_ONCHAIN_SETTLEMENT)`（`channel.rs:12264` 在 `ShuttingDown` 态下据此跳过 `progress_close_v2` 属既有逻辑）。
- Observable: 情况（a）初始 `10s` 内代理记录的 `send_transaction` / `get_transaction`（若有）均严格属于 `coop_tx`，单调 `90s` 内捕获 `send_transaction` 均严格等于 `coop_tx`（零 `COMMIT_LOCK_CODE_HASH` 交易）且 `get_transaction` 集合严格等于 `{coop_tx}`（未追踪本端承诺），`coop_tx` 满 `+4` 后双端均在单调 `120s` 内（`< 300s`）转为 `Closed / {"COOPERATIVE"}`（`hash == coop_tx`）；情况（b）`sup_commit_tx`（含 commitment lock）满 `+4` 后先重启 `initiator_coop`，单调 `60s` 内（在重启 `peer_coop` 之前）转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`（`hash == sup_commit_tx`），且该重启至关闭窗口内 `send_transaction == []`（仅确认无意外广播，不单独证明 Path 1 不重播或抑制 `progress_close_v2` 重播 `sup_coop_tx`，原因见上文契约校准备注）；随后重启的对端经周期性检查转为 `Closed / {"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}`（`hash == sup_commit_tx`）。
- Basis: [Fiber PR #1846](https://github.com/nervosnetwork/fiber/pull/1846) diff 与实测源码（行号锚定 `b417b1dc`：`network.rs:279-283, 433-443, 5707`、`channel.rs:2394-2397, 5674, 5777, 12251-12360`、`in_flight_ckb_tx_actor.rs:345-355`）。
- Source: explicit
- Testing: required

### SPEC-04：Path 2 周期性检查识别本端承诺并允许 `ChannelReady` 收口
- Condition: 本端承诺交易已上链并满 4 确认，但节点本地状态因恢复 `ChannelReady` 备份（或未落盘即崩溃）仍为 `ChannelReady`，且与对端保持离线隔离。
- Expected: 重启初期不触发 Path 1（保持 `ChannelReady`）；当约 `300s` 的周期性关闭检查发现消费 funding cell 的已确认交易匹配本端 `CommitmentLock` 时，将其送入确认追踪器并经放宽后的状态迁移规则转为 `Closed(UNCOOPERATIVE_LOCAL | WAITING_ONCHAIN_SETTLEMENT)`，记录该本端承诺交易哈希。
- Observable: 重启后 `list_peers` 为空且 `>= 15s` 内保持 `ChannelReady`；单调 `420s` 内转为 `Closed / {"UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == tx_local`，`include_closed=False` 不再返回。
- Basis: [Fiber PR #1846](https://github.com/nervosnetwork/fiber/pull/1846) diff（`network.rs:5718-5783`、`channel.rs:10771-10774`）。
- Source: explicit
- Testing: required

### SPEC-05：对端独立观测到远端非协作关闭与一致哈希
- Condition: 发起方广播的本端承诺交易已上链，对端节点在线运行。
- Expected: 对端经周期性关闭检查识别出该交易匹配远端 `CommitmentLock`，独立将通道转为 `Closed(UNCOOPERATIVE_REMOTE | WAITING_ONCHAIN_SETTLEMENT)`，并记录同一本端承诺交易哈希（而非 `None` 或其他后续消费交易）。
- Observable: 对端 `list_channels(include_closed=true)` 在单调 `420s` 内变为 `Closed / {"UNCOOPERATIVE_REMOTE", "WAITING_ONCHAIN_SETTLEMENT"}`，`shutdown_transaction_hash == commitment_tx`；`include_closed=False` 不再返回。
- Basis: `crates/fiber-lib/src/fiber/network.rs:5736-5763` 及仓库 `AGENTS.md` 双端独立验证要求。
- Source: explicit
- Testing: required

### SPEC-06：已撤销旧承诺被惩罚消费后的哈希归属与余额守恒
- Condition: 发起方回滚至旧状态备份 `K` 并强关广播已撤销承诺 `tx_K`；停机期间 `tx_K` 上链（`>= +4`）且对端 `WatchtowerActor` 提交惩罚交易 `rev_tx` 消费 `tx_K:0` 并上链确认；随后发起方从 `K` 的 pending-close 目录重启。
- Expected: `get_transaction(tx_K)` 仍返回 `Committed`，发起方按 `SPEC-01` 以 `tx_K`（而非 `rev_tx`）收口；对端惩罚交易将通道全部资金（扣除 `tx_K` 与 `rev_tx` 两笔矿工费）扫入对端锁脚本，作弊方链上余额不增加。
- Observable: `initiator_rev` 单调 `60s` 内转为 `Closed` 且 `shutdown_transaction_hash == tx_K != rev_tx`；`peer_rev` `rev_tx` 全部输出锁为 `peer_rev`、链上余额净增精确等于 `rev_funding_cap - fee_k - fee_rev`、`initiator_rev` 链上余额净增 `0`；`peer_rev` 单调 `420s` 内转为 `Closed` 且 `shutdown_transaction_hash == tx_K != rev_tx`。
- Basis: [Fiber Issue #1845](https://github.com/nervosnetwork/fiber/issues/1845)、`crates/fiber-lib/src/ckb/tx_tracing_actor.rs:413` 及 CKB 交易资金守恒规则。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期（Oracle）**：
  - 交易身份与确认高度：全部从 CKB RPC 独立验证——通过 `pool_spend` 校验输入 `previous_output == funding_outpoint`，通过 `get_transaction(h, "0x0")` 经 `commitment_hash_without_deps` 独立核算去 `cell_deps` 哈希与强关前 `latest_commitment_transaction_hash` 一致，通过 `COMMIT_LOCK_CODE_HASH` 区分强关承诺与协作关闭交易，通过 `get_transaction` / `get_header` 取得实际 `commit_block` 并严格校验 `tip == commit_block + 3` 与 `+ 4`。
  - 禁止主动重播：`CkbRpcProxy` 仅作只读转发记录，以重启前游标截取窗口，验证 `send_transaction == 0`；并在 `LFCR-02` 子场景 A 与 B 同时验证 `get_transaction(commit_tx_a/b) >= 2` 以排除“追踪器根本未启动”导致的假通过。
  - 资金守恒（`LFCR-04`）：使用全新非矿工账户，直接从链上各笔交易输入/输出容量独立计算 `fee_k` 与 `fee_rev`，通过 CKB 索引器 `get_cells_capacity` 验证 `peer_rev_chain_after - peer_rev_chain_before == rev_funding_cap - fee_k - fee_rev` 且 `initiator_rev_chain_after == initiator_rev_chain_before`（stock `ee646fd` 实测参考：`funding=220000000000`、`fee_k=457`、`fee_rev=711`、`net=219999998832` Shannons）。
- **实际入口与观察（Entry / Observation）**：
  - 所有被测节点均通过公开 JSON-RPC（`open_channel`、`send_payment`、`shutdown_channel`、`list_channels`、`list_peers`、`connect_peer`）、真实 P2P 与运维操作（`stop`/`start`、清除 `bootnode_addrs`、`shutil.copytree` 备份/恢复、停止矿工、精确出块、`clear_tx_pool`）驱动。
  - 状态标志使用 `framework/helper/channel_upgrade.py` 的 `state_flags()` 解析为精确 token 集合（禁止子串匹配），同时核对 `include_closed=False` 列表移除与 `shutdown_transaction_hash` 精确值（确认前严格 `is None`，确认后严格等于 `commitment_tx` / `coop_tx`）。
- **证明边界（Layer）**：
  - 证明层：真实构建的多进程 devnet `fnn` 节点（未修改 stock `develop`）+ 真实 CKB devnet 节点（`0.202.0`）+ 真实 P2P 与 CKB RPC。
  - 区分 Path 1 与 Path 2：Path 1 恢复严格限定在单调 `60s`（远小于硬编码 `300s` 的 `CheckChannelsShutdown`），`LFCR-05` 额外验证重启初期 `>= 15s` 仍为 `ChannelReady` 且最终在 `420s` 内经 Path 2 收口。
  - 局限与反假阳性：`+3` vs `+4` 确认门限仅在 Path 1（`LFCR-01`）直接验证，Path 2（`LFCR-05`）复用同一 `InFlightCkbTxActor` 追踪器。本仓库 `fiber.yml` / `prepare.sh` 在 `v0.11.0` 分支默认 `GitBranch` 仍为不含 `#1846` 的 `v0.11.0-rc2`，CI 需显式使用 `GitBranch=develop`（或含 `#1846` 的后续 tag）运行 `fiber_test_shutdown_channel_update_channel_issue`。
