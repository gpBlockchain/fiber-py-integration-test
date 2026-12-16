# 通道出资拒绝重复对端交易条目用例

## 导读

- **这个改动要做什么**：在双方协商通道出资交易时，如果对端把同一笔资金输入、同一条脚本依赖或同一个区块头依赖重复塞进交易，节点会第一时间拒绝并中止开通道，不再去查链，也不再把同一笔资金算两遍。
- **行为变化**：改动前 → 对端可以重复填入同一笔未花费资金，让受害节点多次查链并把同一笔 CKB 或 UDT 额度算成双份，从而接受一笔在链上根本无法确认的交易，可能把通道拖延到出资超时（双边出资时还会继续占用受害方自己的资金输入）；重复依赖同样会先浪费链上查询，再在链上失败。改动后 → 受害节点在发起任何链上可用性查询和出资核算之前就拒绝该更新，立刻把通道标为出资中止、本地持久化失败原因、释放已预留的本端资金，并向对端发送通用的中止通知（不泄露本地诊断）。该变化作用于包含此修复的真实 `develop`（及后续发布版本）节点。
- **最怕出什么问题**：重复资金输入（包括改写输入时间锁字段试图绕过判重，或单笔 UDT 资金不足但翻倍达标）没被拦截而继续查链或被接受；双边出资中对端复用受害方本地输入被拒后，受害方预留资金没在当前进程释放导致无法复用原资金重开通道；重复依赖穿透前置校验；或者判重过度收紧，把指向同一链上单元但依赖类型不同的合法组合误拒。
- **能测到什么**：按项目黑盒回归边界，以未修改的正式节点作为受害方（配合独占的只读 CKB RPC 代理按目标输入记录链上查询与广播请求），以扩展后的恶意对端工具经公开 P2P 协议发送构造后的出资更新消息，可端到端覆盖重复 CKB 输入、重复 UDT 输入双算拦截、双边出资复用受害方本地输入与进程内预留释放、重复脚本依赖、重复区块头依赖，以及同链上单元不同依赖类型的正向边界对照，并在受害方与对端分别独立核对结果。既有正常单/双边 CKB/UDT 开通、外部出资原始交易防篡改以及双节点共用出资密钥触发锁冲突的回归已由现有套件覆盖，本批复用不重复造用例。
- **测不到的**：校验置于不同内部执行器所带来的微秒级本地队列开销差异，不符合用例偏好（无外部可观察的稳定黑盒判据）。此外，同一笔交易同时将某个单元既作输入又作依赖不属于本次改动的判重规则（CKB 允许该用法且不会导致出资双算），不作为本批拒绝用例。

依据：[Fiber PR #1850](https://github.com/nervosnetwork/fiber/pull/1850)（head `3020b1d55f1ddb3c22a6f16fceca4dd450ea7c20`，merge commit `0b67efdc6625b1e777887865584bdc0325ff91c4`，parent `b417b1dcd20cb7d3d56fb2976505ac7f3df0a07a`，已包含于 `develop` `ee646fd588a24b95d504d45fbd40fb3311cdca42`）；测试仓库基线 `origin/v0.11.0`（`9bbe596addbaccf05f403a43866fdda9f72fe98f`）；相关源码见附录 `Spec`。自动化已基于独立 V2 恶意对端分支 [gpBlockchain/fiber · p2p-tap-v0.11.0](https://github.com/gpBlockchain/fiber/commit/ec336353fd52d8edb744b8af087527cbd546eaa6)（`ec336353fd52d8edb744b8af087527cbd546eaa6`，零 `channel.rs` 改动，支持 `TxUpdate` 无损读写、`TxAbort` 载荷观测与带载荷投递及接收方 `temp -> final` 拦截重映射）、`framework/ckb_rpc_proxy.py` 只读请求记录以及独立 V2 攻击构建目标（`ATTACK_P2P_V011_DEV` / `@requires_attack_fnn_v011`）完成落地。

## 需要你决定

无（G1 各项决策已锁定：`FDUP-01`～`FDUP-05` 断言受害方精确本地 `failure_detail == "Peer sent us an invalid funding tx"` 并保留同进程恢复与重启持久化；保留 `FDUP-06` 作为正向对照；`AGENTS.md` 规范修订随本 PR 提交；`p2p-tap-v0.11.0` 与 `attack-p2p-v0.11.0/fnn` 独立拆分，不改动既有 `v0.10.0` `attack-full-payment-hash/fnn`）。

## 用例

公共约定：
- **拓扑与角色**：本地 CKB devnet，两端凭节点能力协商 Channel V2（通道设为 `public=true`）。`victim` 为未修改的正式 `CURRENT_DEV` 节点，独占一台 `CkbRpcProxy` 接入本地 CKB（代理新增只读请求记录，保存每个请求的 `method` 与完整 `params`，按窗口过滤目标 `OutPoint` 的 `get_live_cell` 及 `send_transaction`）；`attacker` 为启用开发 RPC 的 `p2p-tap` 对端，经 `P2pPeer` 控制；`healthy_peer` 为第三台未修改的正式 `CURRENT_DEV` 节点，用于恢复开通道验证。
- **注入前公开屏障**：每条用例（含 `FDUP-01` 两个变体）均使用独立的开通道尝试。注入构造后的 `TxUpdate` 前，通过公开 RPC 与对端拦截队列确认：(1) 双方已连接并完成 `OpenChannelV2`/`AcceptChannelV2`，映射到同一最终 `channel_id`；(2) 按角色核对可中止状态——首轮注入用例（`FDUP-01/02/04/05/06`）中 `victim`（接收方）处于 `NegotiatingFunding`、`attacker`（发起方）处于 `CollaboratingFundingTx` 且出站 `TxUpdate` 已被扣留；次轮注入用例（`FDUP-03`）中双方均处于 `CollaboratingFundingTx`，`attacker`（接收方）已扣留出站 `TxUpdate` 并同时阻断（`drop_out` 或不放行 `hold_out`）紧随发出的出站 `TxCompleteV2`；(3) `FDUP-06` 注入前在 `attacker` 上额外设置 `capture_in=["TxUpdate", "TxCompleteV2", "TxAbort"]`（阻断投递至 `attacker` 本地 actor），防止 `attacker` actor 因 `outputs[1]` 与本地未修改基线不同而反向发送 `TxAbort`；(4) 记录该时刻的 `victim` 代理请求游标作为观测窗起点。
- **首轮基线与费用核算（确保非目标校验全部通过）**：
  - `FDUP-01`（CKB 单边）：`attacker` 钱包预置两枚各 `220 CKB` 的独立 live cell（总计 `440 CKB`），向 `victim` 发起 `funding_amount = 300 CKB`（含 V2 预留 `100 CKB`；`victim` 自动接受时出资 `100 CKB` 储备）。确认扣留的合法基线 `TxUpdate` 选中该两枚输入、`outputs[0] = 300 CKB`、找零 `outputs[1] ≈ 139.99 CKB`（远高于 `61 CKB` 最低占用）且满足声明 `funding_fee_rate`。仅将 `inputs[1]` 替换为 `inputs[0]` 副本（变体 A：`since` 同为 `0x0`；变体 B：`inputs[1].since = 0x1`），交易序列化字节数与找零不变，去重真实输入 `220 CKB < 300 CKB`，双算后 `440 CKB` 满足原校验。
  - `FDUP-02`（UDT 单边）：使用 `10^8` 最小单位精度（与框架一致），`victim` 与 `healthy_peer` 按相同 UDT 类型脚本启动（默认 `auto_accept_amount = 10^9` 可自动接受，或在节点配置显式设 `fiber_auto_accept_amount = "0"`），且 `victim` 钱包持有同类型 UDT 与纯 CKB 以支持恢复开 UDT 通道。`attacker` 钱包经既有 `issue_udt_tx` 预置两枚同类型 UDT live cell，每枚含 `600 × 10^8` UDT 及 `500 CKB` 容量（总计 `1200 × 10^8` UDT、`1000 CKB`），向 `victim` 发起 `funding_amount = 1000 × 10^8` UDT 的通道（`victim` 自动接受时 UDT 份额为 `0`，仅负自身 UDT 通道储备 `181 CKB`）。确认扣留的合法基线 `TxUpdate` 选中该两枚 UDT 输入、`outputs[0]` 含 `1000 × 10^8` UDT 与 `181 CKB` 储备、UDT 找零 `200 × 10^8` UDT 与 `142 CKB`、CKB 找零约 `676.99 CKB`（`1000 - 181 - 142 >> 61 CKB`，满足首轮 `funding_fee_rate`）。仅将 `inputs[1]` 替换为 `inputs[0]` 副本（去重真实 UDT `600 × 10^8 < 1200 × 10^8` 不足，双算 `1200 × 10^8` 达标；CKB 容量、字节数与首轮费率不变）。
  - `FDUP-03`（CKB 双边复用本地输入）：关闭 `attacker` 自动接受。经 CKB 索引器确认 `victim` 账户**仅有单一可用 cell `local_in`**（`400 CKB`），向 `attacker` 发起 `funding_amount = 300 CKB`；`attacker` 持有独立 `400 CKB` 输入，以 `funding_amount = 300 CKB` 调用 `accept_channel`，同时扣留出站 `TxUpdate` 并阻断出站 `TxCompleteV2`。确认扣留的合法双边 `TxUpdate` 含 `[local_in, attacker_in]`、完整保留 `victim` 找零且 `outputs[0] = 600 CKB`（覆盖双方金额与储备），将 `inputs[1]` 替换为 `local_in` 后注入 `victim`。
  - `FDUP-04` / `FDUP-05` / `FDUP-06`（依赖条目）：`attacker` 持有单一 `400 CKB` live cell 发起 `funding_amount = 300 CKB` 通道（找零约 `100 CKB`）。追加依赖后，按新交易的 `serialized_size_in_block()` 重新计算声明 `funding_fee_rate` 所需手续费，从找零输出扣减足额费用差额并保留找零 `>= 61 CKB`（确保不触发 `PeerFundingFeeTooLow`）；`FDUP-04` 保持总 `cell_deps <= 8`（首轮本地交易为空，对端新增等于总数），`FDUP-05` 使用两个相同的真实 devnet 区块头哈希且保持总序列化大小同时低于复杂度上限与 P2P 帧长上限（均为 `133,120` 字节）。
- **双端统一观察与耗时预算**：
  - **受害方（`victim`）**：(1) 代理窗口内（注入前游标至同 `channel_id` 终态，早于恢复开通道与链上余额复查）对目标构造输入 `OutPoint` 且 `with_data=true` 的 `get_live_cell` 次数：负例为 `0`、`FDUP-06` 为 `>= 1`；同一隔离窗口内代理记录的 `send_transaction` 请求数为 `0`，再辅以 CKB `get_raw_tx_pool` 与 `get_transaction(forged_tx_hash)` 为 `None` 或 `status == "unknown"` 且 `transaction is None`；(2) 轮询单次尝试客户端（单次超时 10 秒，轮询上限 30 秒，远早于节点默认 24 小时出资超时），确认 `channel_id` 已从 `list_channels(include_closed=true)` 移除（即 `on_channel_actor_stopped` 完成 `RemoveFundingTx` 与 `ChannelActorState` 清理）且 `list_channels(only_pending=true)` 按最终 `channel_id` 查得持久化的 `Closed/FUNDING_ABORTED`、`channel_outpoint is None` 与精确 `failure_detail == "Peer sent us an invalid funding tx"`；(3) `FDUP-03` 须先在**同一进程、不补资**下让 `victim` 与 `healthy_peer` 新开通道至双端 `ChannelReady`（上限 120 秒），并查链上已确认 funding 交易证实确已花费 `local_in`，再重启 `victim`（RPC 恢复上限 120 秒，覆盖 debug 构建 scrypt 解密耗时）复查原失败记录持久化；其他负例亦检查重启持久化与恢复开通道（同资产，核对 `victim` 与 `healthy_peer` 双方均对新 `channel_id` 进入 `ChannelReady`）。
  - **对端（`attacker`）**：负例在 15 秒内未捕获 `TxCompleteV2`/`CommitmentSignedV2`/`TxSignatures`；通过带载荷投递接口 `wait_deliver_messages("TxAbort")` 核对受害方发来的 `TxAbort` 原始载荷精确为 `"Funding aborted"`（无附带本地诊断）并投递给 `attacker` channel actor，30 秒内确认 `channel_id` 已退出 `list_channels(include_closed=true)` 且 `list_channels(only_pending=true)` 返回持久化的同一最终 `channel_id` `Closed/FUNDING_ABORTED`、`channel_outpoint is None` 与匹配 `[Channel Hash256(<id>)] Received TxAbort from peer during state <state>: Funding aborted` 的 `failure_detail`；协商出资额为各用例约定值，失败中止后双方实际扣款与待结算金额均为 `0`，由链上新鲜 `get_live_cell` 核对失败通道相关原输入的容量与 UDT 数据保持 `live`。
  - 下表预计耗时不含编译时间；单条总失败上限为 4–9 分钟（启动与建连各限 30 秒，中止观测限 30 秒，重启限 120 秒，恢复开通道限 120 秒）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `FDUP-01` | - [x] 两次独立开通中，`attacker`（两枚 `220 CKB` cell）向 `victim` 发起 `300 CKB` 通道，扣留首轮合法 `TxUpdate` 后将 `inputs[1]` 替换为 `inputs[0]` 副本（变体 A 同 `since=0x0`；变体 B `since=0x1`）经 P2P 注入（预计 3–5 分钟，上限 9 分钟） | 两变体均满足——受害方：代理窗口内目标输入 `get_live_cell(with_data=true)` 与 `send_transaction` 均为 `0`，30 秒内 `Closed/FUNDING_ABORTED` 且重启后保留精确 `failure_detail == "Peer sent us an invalid funding tx"`，同进程可与 `healthy_peer` 正常新开 CKB 通道至双端 `ChannelReady`；对端：未收推进/签名消息，收到精确载荷 `"Funding aborted"` 的 `TxAbort` 并转为 `Closed/FUNDING_ABORTED`，双方原输入链上仍 `live`、实扣与待结算均为 `0` | 重复 CKB 输入或修改 `since` 绕过判重导致额度双算、浪费链上 RPC 或拖延开通道 | P0 |
| `FDUP-02` | - [x] `attacker`（两枚各 `600 × 10^8` UDT / `500 CKB` cell）向 `victim` 发起 `1000 × 10^8` UDT 通道，扣留首轮合法 `TxUpdate` 后将 `inputs[1]` 替换为 `inputs[0]` 副本（真实 UDT `600 × 10^8` 不足、双算 `1200 × 10^8` 达标）经 P2P 注入（预计 2–4 分钟，上限 6 分钟） | 受害方：代理窗口内目标输入 `get_live_cell(with_data=true)` 与 `send_transaction` 均为 `0`，30 秒内 `Closed/FUNDING_ABORTED` 且重启后保留精确 `failure_detail == "Peer sent us an invalid funding tx"`，自身储备 CKB 与 UDT 未消耗且同进程可与 `healthy_peer` 新开同类型 UDT 通道至双端 `ChannelReady`；对端：未收推进/签名消息，收到精确 `"Funding aborted"` 的 `TxAbort` 并转为 `Closed/FUNDING_ABORTED`，原 UDT 输入链上容量及代币数据均保持 `live`、实扣 `0` | 单枚不足额 UDT cell 被重复填入后在出资核算中双算达标并接受不可上链交易 | P0 |
| `FDUP-03` | - [x] `victim` 账户仅有单一 `400 CKB` cell `local_in`，向关闭自动接受的 `attacker` 发起 `300 CKB` 通道；`attacker` 以 `300 CKB` 接受并扣留出站 `TxUpdate` 同时阻断 `TxCompleteV2`，将 `inputs[1]` 替换为 `local_in`（`[local_in, local_in]`，保留原输出）经 P2P 注入 `victim`（预计 3–5 分钟，上限 7 分钟） | 受害方：代理快照后目标 `local_in` 的 `get_live_cell(with_data=true)` 与 `send_transaction` 均为 `0`，30 秒内 `Closed/FUNDING_ABORTED`；**重启前不补资**即与 `healthy_peer` 建成新通道且链上 funding 交易实际花费 `local_in`；随后重启仍保留原失败记录且精确 `failure_detail == "Peer sent us an invalid funding tx"`（确认替代改动前的锁冲突文案）；对端：收到精确 `"Funding aborted"` 的 `TxAbort` 并转为 `Closed/FUNDING_ABORTED`，对端 `attacker_in` 链上仍 `live`、实扣 `0` | 对端复用本地输入时仍触发查链、导致 `local_in` 留在排除表无法复用，或未能中止对端 | P0 |
| `FDUP-04` | - [x] `attacker`（`400 CKB` cell）向 `victim` 发起 `300 CKB` 通道，扣留首轮合法 `TxUpdate` 后在 `cell_deps` 追加一条同 `OutPoint` 且同 `dep_type` 的重复依赖（总依赖数 `<= 8`），并调减找零补足增量字节手续费后经 P2P 注入（预计 2–3 分钟，上限 6 分钟） | 受害方：代理窗口内目标输入 `get_live_cell(with_data=true)` 与 `send_transaction` 均为 `0`，30 秒内 `Closed/FUNDING_ABORTED` 且重启保留精确 `failure_detail == "Peer sent us an invalid funding tx"`，可立即与 `healthy_peer` 新开 CKB 通道至双端 `ChannelReady`；对端：未收推进/签名消息，收到精确 `"Funding aborted"` 的 `TxAbort` 并转为 `Closed/FUNDING_ABORTED`，原输入链上仍 `live`、实扣 `0` | 重复 `cell_deps` 穿透前置校验并触发无效链上查活，最终因 `DuplicateCellDeps` 无法上链 | P1 |
| `FDUP-05` | - [x] `attacker`（`400 CKB` cell）向 `victim` 发起 `300 CKB` 通道，扣留首轮合法 `TxUpdate` 后在 `header_deps` 写入两个相同的真实 devnet 区块头哈希（总大小低于复杂度与 P2P 帧长上限 `133,120` 字节），并调减找零补足增量字节手续费后经 P2P 注入（预计 2–3 分钟，上限 6 分钟） | 受害方：代理窗口内目标输入 `get_live_cell(with_data=true)` 与 `send_transaction` 均为 `0`，30 秒内 `Closed/FUNDING_ABORTED` 且重启保留精确 `failure_detail == "Peer sent us an invalid funding tx"`，可立即与 `healthy_peer` 新开 CKB 通道至双端 `ChannelReady`；对端：未收推进/签名消息，收到精确 `"Funding aborted"` 的 `TxAbort` 并转为 `Closed/FUNDING_ABORTED`，原输入链上仍 `live`、实扣 `0` | 重复 `header_deps` 穿透前置校验并触发无效链上查活，最终因 `DuplicateHeaderDeps` 无法上链 | P1 |
| `FDUP-06` | - [x] `attacker`（`400 CKB` cell，预先阻断入站 `TxUpdate`/`TxCompleteV2`/`TxAbort` 投递）向自动接受（负 `100 CKB` 储备）的 `victim` 发起 `300 CKB` 通道，扣留首轮合法 `TxUpdate` 后在 `cell_deps` 追加与已有 `dep_group` 同 `OutPoint` 但 `dep_type=code` 的条目并补足增量费用后经 P2P 注入；观察完成后先由 `attacker` 经 `p2p-tap` 发 `TxAbort` 使 `victim` 中止，再调用公开 `abandon_channel` 清理对端本地记录（预计 1–2 分钟，上限 4 分钟） | 受害方：不因重复依赖拒绝，代理窗口内记录到目标输入 `get_live_cell(with_data=true) >= 1`，通道未进入 `Closed/FUNDING_ABORTED`；对端：未收 `TxAbort`，捕获到 `victim` 发回同一最终 `channel_id` 的下一轮 `TxUpdate`（保留两条不同 `dep_type` 依赖且 `outputs[0]` 增至覆盖双方出资与储备）；按序收尾后 `victim` 为 `Closed/FUNDING_ABORTED`，`attacker` 退出活动通道列表且在 `list_channels(only_pending=true)` 呈现失败记录（`Closed/FUNDING_ABORTED`，`failure_detail` 含 `Channel was abandoned`），双方原输入链上仍 `live` | 依赖判重误仅按 `OutPoint` 过度收紧而偏离 CKB `DuplicateDepsVerifier`，或负例注入通路未达查链层造成假阳性 | P2 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 对端 `TxUpdate` 重复交易条目校验
  - 重复输入 `OutPoint`
    - 重复对端 CKB 输入（同 `since` 与不同 `since` 两个独立开通变体）：FDUP-01 [primary] -> SPEC-01, SPEC-03
    - 重复对端 UDT 输入（单枚不足额、双算达标）：FDUP-02 [primary] -> SPEC-01, SPEC-03
    - 双边出资中对端复用受害方本地输入 `[local_in, local_in]`（同进程释放预留与文案变化）：FDUP-03 [primary] -> SPEC-01, SPEC-03
  - 重复依赖条目
    - 首轮重复 `cell_deps`（同 `OutPoint` + 同 `dep_type`）：FDUP-04 [primary] -> SPEC-02, SPEC-03
    - 首轮重复 `header_deps`（同区块头哈希）：FDUP-05 [primary] -> SPEC-02, SPEC-03
    - 正向边界对照：同 `OutPoint` 但不同 `dep_type`（`dep_group` vs `code`）：FDUP-06 [primary] -> SPEC-04
    - 后续轮次重复已有依赖 / 同时包含多类重复条目：[not_applicable] — 与首轮单类重复走同一全交易 `HashSet` 判重入口且外部可观察结果完全相同，不单独拆行
  - 范围外与既有覆盖边界
    - 同一交易中 `inputs` 与 `cell_deps` 跨集合引用同一 `OutPoint`：[not_applicable] — 不属于 PR #1850 的判重规则（CKB 0.202.0 `resolve_transaction` 允许该用法且不导致出资双算）
    - 既有正常单/双边 CKB/UDT 开通、外部出资原始交易防篡改与同密钥首轮单输入 `PeerInputUsesOurFundingLock` 非回归：[not_applicable] — 已有既有回归套件覆盖（`test_cases/fiber/devnet/open_channel/`、`test_cases/fiber/devnet/open_channel_with_external_funding/test_invalid_signed_tx.py`、`test_cases/fiber/devnet/open_channel/test_funding_abort_detail.py`），按仓库规范复用不重复新增
    - 重复校验置于 `CkbChainActor` 而非 `ChannelActor` 的本地队列调度开销差异：[not_applicable] — 不符合用例偏好：属进程内 actor 调度实现细节，无外部可观察的稳定黑盒判据
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：对端 `TxUpdate` 含重复输入 `OutPoint` 须在链上查活与出资核算前拒绝
- Condition: 处于出资协作阶段的节点收到对端 `TxUpdate`，在通过复杂度预算后，其 `inputs` 中存在两个或多个具有相同 `OutPoint` 的条目（无论 `since` 是否相同、资产为 CKB 或 UDT，或重复引用了本端已有输入）。
- Expected: 节点在发起任何 `get_live_cell` CKB RPC 查询及执行出资额度核算之前拒绝该 `TxUpdate`，返回 `FundingError::InvalidPeerFundingTx`，且不修改本地已保存的 `funding_tx`。
- Observable: 受害方独占 `CkbRpcProxy` 在注入窗口内对目标构造输入 `OutPoint` 且 `with_data=true` 的 `get_live_cell` 请求数为 `0`，且不向对端发出出资推进或签名消息。
- Basis: [Fiber PR #1850](https://github.com/nervosnetwork/fiber/pull/1850) 描述与 diff（`crates/fiber-lib/src/ckb/funding/funding_tx.rs` L929-936 早于 L1108 `get_live_cell` 与 L1133 `verify_peer_funding_contribution`；`crates/fiber-lib/src/ckb/funding/funding_tx/tests.rs` L49-88）。
- Source: explicit
- Testing: required

### SPEC-02：对端 `TxUpdate` 含重复 `cell_deps` 或重复 `header_deps` 须在链上查活前拒绝
- Condition: 处于出资协作阶段的节点收到对端 `TxUpdate`，在通过复杂度预算后，其 `cell_deps` 含完全相同的两项（同 `OutPoint` 且同 `dep_type`），或 `header_deps` 含重复的区块头哈希。
- Expected: 节点在发起任何 `get_live_cell` CKB RPC 查询之前拒绝该 `TxUpdate`，返回 `FundingError::InvalidPeerFundingTx`，且不修改本地已保存的 `funding_tx`。
- Observable: 受害方独占 `CkbRpcProxy` 在注入窗口内对目标输入 `OutPoint` 且 `with_data=true` 的 `get_live_cell` 请求数为 `0`，且不向对端发出出资推进或签名消息。
- Basis: [Fiber PR #1850](https://github.com/nervosnetwork/fiber/pull/1850) 描述与 diff（`crates/fiber-lib/src/ckb/funding/funding_tx.rs` L937-946；`crates/fiber-lib/src/ckb/funding/funding_tx/tests.rs` L90-128）。
- Source: explicit
- Testing: required

### SPEC-03：拒绝后双端安全中止、持久化本地详情、隔离线缆诊断并释放本端预留输入
- Condition: `VerifyFundingTx` 因 `SPEC-01` 或 `SPEC-02` 返回非临时错误 `FundingError::InvalidPeerFundingTx`（含双边出资中对端复用本端已预留输入 `local_in` 的情形），双方通道处于可中止的出资前阶段（`NegotiatingFunding` 或 `CollaboratingFundingTx`）且连接在线。
- Expected: 受害方经 `StopReason::AbortFundingWithDetail` 将通道转为 `Closed/FUNDING_ABORTED`，本地持久化失败详情 `"Peer sent us an invalid funding tx"`（重启后在 `list_channels(only_pending=true)` 仍可见且 `channel_outpoint` 为空；注意复用本地输入时该文案替代了改动前的 `PeerInputUsesOurFundingLock` 具体锁冲突文案），不广播失败交易，并在当前进程通过 `RemoveFundingTx` 释放此前预留的本端输入使后续开通道可直接复用；同时向对端发送公共安全载荷 `"Funding aborted"` 的 `TxAbort`（不泄露本地诊断），对端收到并投递后退出协作转为 `Closed/FUNDING_ABORTED`，双方原输入 cell 均保持未花费。
- Observable: 受害方侧：隔离窗口内代理记录的 `send_transaction` 为 `0`（不含失败交易）；`list_channels(only_pending=true)` 在稳定终态与重启后均保留同 `channel_id` 的 `Closed/FUNDING_ABORTED`、`channel_outpoint is None` 与 `failure_detail`；同进程不补资新开通道进入双端 `ChannelReady`（`FDUP-03` 进一步经链上已确认 funding 交易核对花费了 `local_in`）。对端侧：经带载荷投递确认 `TxAbort` 精确载荷为 `"Funding aborted"`，投递后 `list_channels(only_pending=true)` 为 `Closed/FUNDING_ABORTED` 且 `failure_detail` 匹配 `[Channel Hash256(<id>)] Received TxAbort from peer during state <state>: Funding aborted`；链上新鲜 `get_live_cell` 确认双方原输入容量与 UDT 数据仍为 `live`。
- Basis: 既有中止/持久化/清理路径与 PR #1850 交互的源码观察——`crates/fiber-lib/src/ckb/error.rs` L24-25 / L40-43 / L118-129、`crates/fiber-lib/src/ckb/actor.rs` L289-324、`crates/fiber-lib/src/fiber/channel.rs` L1214-1239 / L4447-4488 / L5160-5172 / L9347-9352 / L9457-9469、`crates/fiber-lib/src/fiber/network.rs` L2572-2625 / L10157-10170、`crates/fiber-lib/src/rpc/channel.rs` L743-807。
- Source: observation
- Testing: required

### SPEC-04：同 `OutPoint` 不同 `dep_type` 的 `cell_deps` 不被视为重复依赖并继续协作
- Condition: 受害方作为 CKB 通道接收方（需出资自身预留 CKB）收到对端首轮 `TxUpdate`，输入合法无重复、复杂度未超限且手续费覆盖追加依赖后的序列化字节数，仅在 `cell_deps` 中对同一个 live `OutPoint` 同时包含 `dep_group` 与 `code` 两条条目。
- Expected: 受害方按完整 `CellDep`（`out_point + dep_type`）判重，与 CKB 0.202.0 `DuplicateDepsVerifier` 对重复依赖检查的语义一致，不在此处拒绝；继续对对端输入执行 `get_live_cell(with_data=true)` 并通过贡献核算，因首轮尚未包含接收方储备而触发下一轮协作，向对端发回包含双方总额且保留两条依赖的新 `TxUpdate`（以及满足完整条件后伴随发出的 `TxCompleteV2`，不发 `TxAbort`）。
- Observable: 受害方独占代理记录到目标输入 `OutPoint` 且 `with_data=true` 的 `get_live_cell >= 1`，通道未转为 `Closed/FUNDING_ABORTED`；对端（预先阻断入站 `TxUpdate`/`TxCompleteV2`/`TxAbort` 投递）捕获到同一最终 `channel_id` 的下一轮 `TxUpdate`（核对两条 `cell_deps` 与 `outputs[0]` 增额）且未收到 `TxAbort`；按序先经 `p2p-tap` 发 `TxAbort` 使 `victim` 中止、再由 `attacker` 调公开 `abandon_channel` 收尾后，双方原输入仍为 `live`。
- Basis: 源码观察与协作轮次推断——`crates/fiber-lib/src/ckb/funding/funding_tx.rs` L937（`HashSet<packed::CellDep>`）、`crates/fiber-lib/src/fiber/channel.rs` L3048-3067 / L9506-9522（`is_tx_final` 未达双方总额时发送 `UpdateChannelFunding`）、CKB 0.202.0 `ckb-verification/src/transaction_verifier.rs` L434 `DuplicateDepsVerifier`（按完整 `packed::CellDep` 判重，仅限于重复依赖检查，不代表链上脚本验证）。
- Source: inference
- Testing: required

## 验证设计

- **独立预期（Oracle）**：
  - 查链前置性与无广播：`victim` 独占 `CkbRpcProxy` 并在自动化阶段新增只读请求记录（保存每次请求的 `method` 与完整 `params`）；窗口严格限定在「确认双方同最终 `channel_id`、各角色处于对应可中止状态、待注消息就绪之后」到「通道到达预期结果之前」，按 `(method == "get_live_cell", out_point == target_outpoint, with_data == true)` 精准匹配，排除 `tx_tracing_actor`（`with_data=false`）、`held_cells`（`include_tx_pool=true`）、gossip 与 watchtower 的背景查询；同一隔离窗口内确认 `send_transaction` 请求数为 `0`，再辅以 CKB `get_raw_tx_pool` 与 `get_transaction(forged_tx_hash)` 返回 `None` 或 `status == "unknown"` 且 `transaction is None`。
  - 负例基线有效性与费用独立核算：所有负例均从 `attacker` 实际生成的合法基线 `TxUpdate` 出发，逐项校验输入集合、容量/UDT 金额、找零占用（`>= 61 CKB`）、声明 `funding_fee_rate` 按修改后交易 `serialized_size_in_block()` 核算的费用以及复杂度与 P2P 帧长限额，确保在未修复版本上均不会因费用不足或结构残缺提前失败；并用 `FDUP-06` 在同一注入入口上证实代理能观测到目标 `get_live_cell(with_data=true)` 且受害方发出下一轮 `TxUpdate`。
  - 资金守恒与同进程释放证明：对失败通道分别核对双方协商出资额、实际扣款与待结算金额（失败后实扣与待结算均为 `0`）以及原输入链上容量/UDT 数据；`FDUP-03` 严格在重启前、同进程、不补资条件下完成新开通道，并通过 CKB `get_transaction` 验证新通道已确认 funding 交易的输入列表实际消费了 `local_in`，排除重启重建掩盖内存预留泄漏的可能。
- **实际入口与观察**：
  - 受害方 `victim` 始终运行未修改的正式 `CURRENT_DEV` 二进制，仅经公开 JSON-RPC、真实 P2P、进程启停与独占只读 CKB RPC 代理观测；轮询失败记录时使用单次尝试、超时受限的 RPC 客户端，不让默认 60 秒重试掩盖瞬态异常。
  - 对端 `attacker` 经扩展后的 `p2p-tap` Dev RPC 控流与注入（自动化前先通过框架单元测试/冒烟验证：无损 `Transaction` JSON 往返、V2 版本化消息名与 `capture_in` 阻断本地投递、接收方 `temp -> final` 拦截重映射、以及非破坏性查看或投递返回 `TxAbort` 原始载荷）；负例据此同时验证精确线缆载荷 `"Funding aborted"` 与 `attacker` channel actor 处理后的 `Closed/FUNDING_ABORTED` 终态。
- **证明边界与 CI 接入**：
  - 证明层：真实构建的多进程 devnet 节点 + 真实 CKB devnet 链 + 真实 P2P 协议。自动化落位 `test_cases/fiber/devnet/security/test_funding_reject_duplicate_peer_entries.py`，长期回归固定使用未修改的 `CURRENT_DEV` 受害节点与独立 V2 攻击二进制 `ATTACK_P2P_V011_DEV`（`download/fiber/attack-p2p-v0.11.0/fnn`，标记 `@requires_attack_fnn_v011`），保留既有 `v0.10.0` `attack-full-payment-hash/fnn` 与旧 `security/` / `compatibility/` 用例不变。
  - 构建与 CI：`scripts/build_attack_fnn.sh --v011` 构建 `develop` 正式 `current/fnn` 与 `gpBlockchain/fiber` `p2p-tap-v0.11.0` 攻击二进制；`.github/workflows/fiber-attack-fnn.yml` 已将触发 `branches` 补入 `v0.11.0`、`paths` 补入 `framework/ckb_rpc_proxy.py`、`pytest.ini` 及相关框架单测，并新增独立 `attack-fnn-v011-regressions` 任务运行 `-m requires_attack_fnn_v011`。
