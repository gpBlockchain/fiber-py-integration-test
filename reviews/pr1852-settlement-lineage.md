# 链上承诺结算转换校验与消费血缘追踪用例

## 导读

- **这个改动要做什么**：把通道强制关闭后的链上承诺结算判断（包含瞭望塔追踪与关闭结算完成检查）从“只看锁脚本前缀和首个输出是否存在”升级为“按链上承诺锁合约规则校验每一步结算转换，并沿真实消费血缘向前追踪”。这样既能避免无关的同前缀垃圾单元格或终态交易上伪造的首个输出误导节点，又能保留带未结清方预留资金的零余额代币后续单元格。
- **行为变化**：改动前 → 任何第三方只要在链上铸造一枚带相同承诺锁前缀的单元格，就能让双方已强关的通道长期卡在“等待链上结算”；若对端在最终结清或撤销交易的首个输出里塞入伪造的同前缀单元格，瞭望塔还会误把它当成有效后续承诺单元格，漏记剩余在途付款的终态结算记录（导致多跳上游无法按时失败退款）并卡住通道关闭收口。改动后 → 节点从初始承诺输出出发，按精确锁脚本沿真实消费链逐跳校验每一笔已确认交易的解锁类型、状态转换与后续输出约束；第三方同前缀垃圾单元格和终态/撤销交易上伪造的首个输出都会被忽略，剩余在途付款按终态正确对账（同时保留同笔交易里已揭露的原像），通道最终收口为已关闭；对于一方已领完代币（或全在途代币 HTLC 解锁归零，包括从有效 0-UDT 后续单元格富余本币扣除少量矿工费的情形）但另一方仍有预留本币的代币通道，只要首个输出携带精确下一状态锁、一致代币类型与 `0u128` 数据，瞭望塔和关闭检查均会继续追踪直到双方领回预留本币后才收口。该变化作用于包含 `#1852` 与 `#1941` 修复的真实节点版本（上游开发分支及之后）；不含修复的旧节点（如 `v0.10.1`）在同前缀垃圾单元格或伪造输出下会卡住。
- **最怕出什么问题**：第三方同前缀垃圾单元格仍让通道永久卡在等待链上结算；最终结清交易伪造同前缀首个输出后，瞭望塔仍去追踪假单元格、漏记剩余在途付款终态（卡死上游多跳付款），或把同一笔交易里已揭露的原像误覆盖成无原像；代币通道一方领完全部代币或全在途 HTLC 解锁归零（含从富余本币扣除矿工费的有效 0-UDT 后续单元格）时，合法保留未结清方预留本币的零代币后续单元格被误判为终态，导致未结清方约 181 CKB 预留资金永久滞留链上无人领取；节点或瞭望塔在部分结算、零代币后续单元格或撤销之后重启，重建不出正确的追踪起点而丢单或误判；新旧版本节点混跑或原地升级旧数据目录时，出现存储不兼容或互相无法识别对方的结算交易。
- **能测到什么**：在本地 CKB devnet（`v0.210.0`）上使用未修改的真实 `release` 节点、公开 RPC 与 P2P 接口、第三方普通链上钱包交易、纯 Python 借助公开 `standalone_watchtower_rpc_url` 协议与 `ckb-cli` 构造的合法链上结算交易以及启停/备份/升级运维操作，可黑盒端到端覆盖：同前缀垃圾单元格与精确锁输出诱饵下的结算收口与资金守恒、一方全额代币结清后的零代币后续单元格追踪与重启后预留本币找回、真实惩罚撤销叠加上链垃圾单元格下的诚实端资金全额追回与通道收口、多跳在途付款部分结清后节点重启恢复与双端对账、终态清扫交易携带伪造首个输出（含非零输入索引）时的上游原像转发与收口、代币零余额下伪造错误哈希首个输出的终态收口与原像保留，以及旧版基线（`V0101_DEV`，`0.10.1`）与新版混跑及旧数据目录原地升级解卡。关于 `nervosnetwork/fiber#1941` 全在途代币 HTLC 解锁归零且从有效 0-UDT 后续单元格扣除手续费的专项覆盖，已由 [reviews/watch_tower/udt-zero-successor-fee-deducted.md](watch_tower/udt-zero-successor-fee-deducted.md)（`UDT-ZERO-01`、`UDT-ZERO-02`，合入 `nervosnetwork/fiber-py-integration-test#195`）独立维护，本文档不再重复建例。
- **测不到的**：
  - 单轮检查分页预算上限与跨多轮续扫（默认每轮 10 页×每页 100 笔交易，即需在同一精确 58 字节承诺锁上制造超过 1000 笔已确认消费诱饵交易）：链上批量构造代价过高且不符合黑盒回归定位，已核查上游 Rust 单元测试覆盖。
  - 索引器滞后（已消费但索引尚未同步）、游标失效报错恢复、链重组导致游标重置、单通道并发单飞锁在任务异常退出时释放、WASM 编译兼容，以及解锁金额大于单元格代币余额时的欠额拦截：均依赖精确的索引器/RPC 故障注入、深层重组时序或内部并发/异常路径，黑盒难以稳定复现，已核查上游 Rust 单元测试（含 `#1941` 新增单测）覆盖。
  - 惩罚撤销交易自身把首个输出伪造成同前缀承诺锁：惩罚撤销签名绑定双方撤销聚合私钥与首个输出内容，公开接口无法在不知道承诺号对应撤销私钥的前提下改写惩罚交易首个输出；黑盒覆盖“真实惩罚撤销 + 链上第三方同前缀垃圾单元格”，伪造撤销首个输出已由上游 Rust 单元测试覆盖。

依据：[nervosnetwork/fiber#1852](https://github.com/nervosnetwork/fiber/pull/1852)（merge commit `b0a0dcf38fcc87f7fbdedf185799e94a482744f8`，基准 `b0a0dcf38^1` = `884469d70d27f18b79b683339bec542b5f81cd15`）、[nervosnetwork/fiber#1941](https://github.com/nervosnetwork/fiber/pull/1941)（head `40bca13d02315bae7505dbbc142a8a8d09b007cd`）、[nervosnetwork/fiber-scripts `commitment-lock`](https://github.com/nervosnetwork/fiber-scripts/blob/main/contracts/commitment-lock/src/main.rs) 合约源码与本仓库 `source/contract/fiber/commitment-lock`（SHA-256 `a7762721ef239b15adbdddca8d772db6e1c001d9f81e23ccc74e1392329931d7`）。**注意：本评审文档未运行独立 B 评审（independent B review），按仓库 Fiber 测试自治流程已推进至自动化实现与实测验证。**

## 需要你决定

- 无（已全部用纯 Python 结算交易构造与标准 CI 旧版基线 `V0101_DEV` 落地，不新增额外攻击二进制，不修改被测 `fnn`，无需额外环境变量）。

## 用例

公共约定：
- **环境与角色**：本地独立 CKB devnet（`v0.210.0`），全量使用未修改的 `release` 构型 `fnn`（`SLIN-01`–`SLIN-06` 使用 `CURRENT_DEV`；`SLIN-07`–`SLIN-08` 搭配 CI 预置的旧版基线 `V0101_DEV` = `download/fiber/0.10.1/fnn`）。所有通道账户采用非矿工独立钱包出资，以便精确到 Shannon 与 UDT 最小单位对账；端口按类/方法单调递增，停双端时优先停出站发起方以规避 Linux `tentacle 0.7.8` `TIME_WAIT` 冲突。
- **公共构造与观察**：第三方垃圾单元格均由独立 CKB 钱包发送真实上链交易生成，锁定在 `COMMIT_LOCK_CODE_HASH`（`hash_type="type"`）且 `args[0..36]` 与目标通道初始承诺输出一致；`SLIN-05`/`SLIN-06` 复用 `framework/helper/commitment_settlement_tx.py`，通过在对端节点启用标准 `fiber_standalone_watchtower_rpc_url`（由纯 Python `WatchtowerRpcRecorder` 捕获对端自身公开瞭望塔载荷并关闭对端内置瞭望塔），再由纯 Python 借助 `ckb-cli util sign-message` 构造共识合法的链上结算交易经 `send_transaction` 上链，被测节点保持黑盒未修改。每次断言均分别检查通道两端（或多跳上游、中继、下游三端）的公开 RPC 状态（`list_channels(include_closed=true)`、`get_payment`、`get_invoice`）及 CKB 链上交易与余额净变化。
- **耗时与等待窗口**：`release` `fnn` 的 `CHECK_CHANNELS_SHUTDOWN_INTERVAL` 硬编码为 `300s` 且启动后不立即触发首轮扫描。实测表明：强关发起方（`UNCOOPERATIVE_LOCAL`）在承诺满 4 确认后即进入 `Closed(WAITING_ONCHAIN_SETTLEMENT)`，并于节点启动后的**首轮 `~300s` 周期**清除该标志（等待窗口 `420s`）；被强关的对端（`UNCOOPERATIVE_REMOTE`）在首轮 `~300s` 周期才从 `ChannelReady` 转为 `Closed(UNCOOPERATIVE_REMOTE | WAITING_ONCHAIN_SETTLEMENT)`，并在**第二轮 `~600s` 周期**才执行结算收口清除该标志（等待窗口 `720s`）。`fiber_watchtower_check_interval_seconds` 统一设为 `3s` 仅加速瞭望塔扫描，不影响 `300s` 关闭检查周期。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `SLIN-01` | - [x] `alice` 与 `bob` 开通公开 CKB 通道并强关上链；第三方钱包在链上铸造一枚同 36 字节前缀的 `commitment-lock` 垃圾 live cell，并再向初始承诺的精确 58 字节锁脚本发送一枚无关输出诱饵（产生精确锁 `Output` 索引记录）；推进 epoch 使双方完成正常两步结算（`0xFE` 与 `0xFF`）并确认，随后等待关闭结算检查周期（预计 11–12 分钟，含对端双轮 300s 周期） | **链上与余额**：双方均通过正常两步结算领回各自应得 CKB（扣除真实矿工费精确到 Shannon），第三方垃圾 cell 与精确锁输出诱饵仍为 `live`。**我方（`alice`）与对端（`bob`）**：在双方结算均未完成前保持 `Closed / WAITING_ONCHAIN_SETTLEMENT`；双方结算完成后，强关发起方 `alice` 在 `420s` 内、远端对端 `bob` 在 `720s` 内（经首轮入闭+次轮收口）均清除 `WAITING_ONCHAIN_SETTLEMENT` 收口为 `Closed`，不受第三方垃圾 cell 与精确锁输出诱饵干扰 | 第三方同前缀垃圾单元格永久卡死诚实节点的通道关闭收口（前缀 DoS）；精确锁查询被无关 `Output` 索引记录干扰而漏找真实消费交易 | P0 |
| `SLIN-02` | - [x] `alice` 与 `bob` 开通单边出资代币通道（`alice` 持有 `300 UDT`，`bob` 持有 `0 UDT`，双方均有预留 CKB 且结算公钥非零）；强制关闭后推进至延迟到期，待 `alice` 先完成第一笔结算领走全部 `300 UDT`（链上产生携带 `0 UDT` 与 `bob` 预留 CKB 的合法后续 `output[0]`）；在 `bob` 尚未结算前停止并重启 `bob`（并验证该 0-UDT 后续 cell 存活期间的状态），随后放行 `bob` 瞭望塔完成第二步结算并等待关闭收口（预计 11–12 分钟） | **链上与余额**：`alice` 第一笔结算交易的 `output[0]` 携带精确下一状态哈希、`args[56]=0x01`、相同代币类型脚本、`0 UDT` 数据及 `bob` 预留 CKB；`bob` 重启后其瞭望塔自动重建对该 `output[0]` 的追踪并广播第二笔结算，成功找回 `bob` 全部预留 CKB（扣除矿工费精确到 Shannon），`alice` 精确收到 `300 UDT`。**双端状态**：在 0-UDT 后续 cell 仍为 `live` 期间，`alice` 与 `bob` 均保持 `WAITING_ONCHAIN_SETTLEMENT` 不提前收口；待 `bob` 第二笔结算确认后，`bob`（强关方）在 `420s` 内、`alice`（对端）在 `720s` 内均收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed` | 单边代币通道归零时把合法 0-UDT 后续单元格误判为终态，导致未结清方约 181 CKB 预留资金永久滞留链上；或瞭望塔重启后无法重建 0-UDT 后续单元格追踪 | P0 |
| `SLIN-03` | - [x] `cheater` 与 `honest` 开通 CKB 通道，备份 `cheater` 旧状态 `K`，互转推进至 `N > K` 后回滚 `cheater` 到 `K` 并强关广播已撤销旧承诺 `tx_K`；第三方钱包同时铸造同 `tx_K` 36 字节前缀的垃圾 live cell；启动 `honest` 由其瞭望塔广播撤销惩罚交易 `rev_tx` 消费 `tx_K:0` 并挖块确认，随后重启 `honest` 一次并等待关闭结算检查周期（预计 11–12 分钟，含远端双轮周期） | **链上与余额（仅评估诚实方）**：`rev_tx`（`witness[16]=0x00`）将通道全部资金扫入 `honest` 钱包，净增精确等于 `funding_cap - fee_K - fee_rev`，第三方垃圾 cell 仍为 `live`。**诚实方（`honest`）**：撤销确认并重启后，`honest` 不再重发惩罚交易，在 `720s` 内（首轮转 `UNCOOPERATIVE_REMOTE` + `WAITING_ONCHAIN_SETTLEMENT`、次轮识别撤销消费结束承诺链）将通道收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`（按规则忽略作恶方 `cheater` 自身异常状态） | 撤销惩罚交易未被识别为承诺链终态，或被链上同前缀垃圾单元格阻断，导致诚实方通道永久卡在 `WAITING_ONCHAIN_SETTLEMENT` | P0 |
| `SLIN-04` | - [x] 搭建三跳 `payer <-> relay <-> payee` CKB 通道；`payer` 经 `relay` 向 `payee` 发起两笔持单发票付款 `P1`（`50 CKB`）与 `P2`（`60 CKB`）；在两笔在途付款均已承诺后强关 `relay <-> payee`，同时第三方钱包铸造同前缀垃圾 live cell；先暂停 `relay`，由 `payee` 揭露 `P1` 原像在链上完成第一跳领取（使 `P2` 留在存活后续单元格并发生索引重排）；随后重启 `relay`（模拟部分结算中途重启），待 `relay` 转发 `P1` 后再由 `payee` 揭露 `P2` 原像完成第二跳与双方余额结算并等待关闭收口（预计 7–8 分钟） | **上游付款（`payer`）**：`P1` 与 `P2` 均变为 `Success`（`relay` 重启后重放第一跳提取 `P1` 原像，并在索引重排后准确追踪后续单元格提取 `P2` 原像）；`payer <-> relay` 通道保持 `ChannelReady` 且余额净减精确等于 `110 CKB + p1_fee + p2_fee`。**中继（`relay`）**：`relay` 重启后重建第一跳后续承诺单元格及其剩余追踪列表，完成剩余结算并在第三方垃圾 cell 存活情况下于 `420s` 内将 `relay <-> payee` 收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed` | 多跳部分结算中途重启后瞭望塔丢失剩余在途付款映射或索引错位；第三方垃圾 cell 干扰多跳强关后的通道收口与对账 | P0 |
| `SLIN-05` | - [x] 搭建三跳 `payer <-> victim <-> peer` 公开 CKB 通道（`victim` 为未修改 `fnn`，`peer` 启用 `standalone_watchtower_rpc_url` 指向纯 Python `WatchtowerRpcRecorder` 并关闭内置瞭望塔）；由 `payer` 经 `victim` 向 `peer` 建立在途持单付款 `P1`（`40 CKB`，`peer` 已知原像）后强关 `victim <-> peer`；纯 Python 用捕获的 `peer` TLC 私钥在 `input[1]` 构造第一跳合法原像领取交易释放 `P1` 生成后续单元格 `S1`，待 `victim` 转发 `P1` 并自动结算己方 `0xFE` 生成 `S2` 后，再纯 Python 用 `peer` 结算私钥构造合法终态交易：将 `S2` 放在 `input[1]`（`input[0]` 为手续费 cell），解锁 `peer` 最终余额 `0xFF`（触发 `two_parties_all_settled`），并故意在 `output[0]` 放入携带精确下一状态哈希与 `0x01` 标志的伪造同前缀 live cell；确认后重启 `victim` 一次等待收口（预计 7–8 分钟） | **被测节点（`victim`）** 从非零输入索引 `witnesses[1]` 准确提取 `P1` 原像并向上游 `payer` 结清（`P1` 为 `Success`），面对终态交易上伪造的精确 `next_hash` `output[0]` 绝不追踪（假 cell 保持 `live`），且 `victim` 重启后在 `420s` 内将 `victim <-> peer` 收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`；**上游（`payer`）** `P1` 精确扣款（`40 CKB + p1_fee`）、`payer <-> victim` 通道保持 `ChannelReady` | 终态清扫交易伪造同前缀 `output[0]` 时，瞭望塔或关闭检查误追假单元格而永久卡住通道收口，或非零输入索引 witness 读取错位导致原像提取失败 | P0 |
| `SLIN-06` | - [x] 搭建三跳 `payer <-> victim <-> peer` 单边代币通道（`victim` 未修改，`peer` 挂载 `WatchtowerRpcRecorder` 并关闭内置瞭望塔）；调整 `victim <-> peer` 余额为 `victim=200 UDT`、`peer=800 UDT` 后由 `payer` 经 `victim` 向 `peer` 发起 `200 UDT` 持单付款 `P_udt`（此时 `victim` 剩余 `0 UDT`、`peer=800 UDT`、`P_udt=200 UDT`）；强关 `victim <-> peer` 后暂停双端，纯 Python 构造合法链上结算交易（承诺 cell 在 `input[1]`）同笔解锁 `P_udt`（附真实原像）与 `peer` 余额 `0xFE` 使剩余代币 `new_amount == 0`（`victim` `0xFF` 公钥非零，未达双方全结清），并在 `output[0]` 放入错误状态哈希的伪造同前缀 0-UDT cell；确认后重启 `victim` 观察对账与收口（预计 6–7 分钟） | **被测节点（`victim`）** 识别该伪造 `output[0]` 不满足完整后续单元格不变量，将其归类为终态而非有效后续，忽略伪造 `output[0]`（保持 `live`），从 `witnesses[1]` 保留并转发 `P_udt` 原像使上游 `payer` 付款变为 `Success`，且在 `420s` 内将 `victim <-> peer` 收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed` | 代币通道归零时若未严格校验 `output[0]` 完整不变量（仅凭前缀放行），攻击者可借伪造 `output[0]` 永久阻塞被害方通道收口，或误把终态归零交易当作异常而丢失同笔原像证明 | P1 |
| `SLIN-07` | - [x] 启动旧版基线节点 `old_node`（`V0101_DEV`，`0.10.1`，不含 `#1852`）与新版节点 `new_node`（`CURRENT_DEV`，含 `#1852` / `#1941`）混跑：同时开通三条跨版本通道——CKB 通道（含 1 笔在途原像 HTLC）、旧版出资单边 `300/0 UDT` 代币通道、新版出资单边 `300/0 UDT` 代币通道；分别强关并完成全部链上结算，等待双方周期检查（预计 11–12 分钟） | **双端（`old_node` 与 `new_node`）** P2P 建连、通道开通、付款、强关及多步结算全部互通无报错；CKB 通道与双向单边 UDT 通道均各由出资方精确收回 `300 UDT`，无论哪一方先结清全部 UDT，另一方瞭望塔均能正确识别 0-UDT 后续单元格并找回预留 CKB，且强关发起方在 `420s` 内、对端在 `720s` 内均收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed` | 滚动升级过渡期内新旧节点混跑时，新版转换校验误拒旧版生成的合法结算交易，或新版代币结算输出钳制/格式导致旧版无法继续结算 0-UDT 后续单元格 | P1 |
| `SLIN-08` | - [x] 使用旧版基线节点 `old_a` 与 `old_b`（`V0101_DEV`，`0.10.1`）开通 CKB 通道并由 `old_a` 强关；第三方钱包铸造同前缀垃圾 live cell；双方完成全部链上结算后等待超过首轮关闭检查周期（`>= 325s`），确认 `old_a` 复现卡在 `Closed / WAITING_ONCHAIN_SETTLEMENT`；随后优雅停止 `old_a`，保留同一数据目录原地改用新版 `CURRENT_DEV` 启动，不清除链上垃圾 cell，等待下一轮关闭检查周期（预计 11–12 分钟） | **升级前（`old_a`）** 在首轮周期后仍停留在 `Closed / WAITING_ONCHAIN_SETTLEMENT`；**原地升级后（`old_a` -> `CURRENT_DEV`）** 正常打开既有 RocksDB 数据目录无迁移报错或崩溃，在链上垃圾 cell 仍为 `live` 的前提下于 `420s` 内自动将原通道收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`，而未升级的对端 `old_b` 仍保持卡在 `WAITING_ONCHAIN_SETTLEMENT` | 旧节点因前缀垃圾单元格卡在等待结算后，原地升级新版二进制时因持久化格式不兼容报错，或升级后仍无法自动解卡既有卡死通道 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 链上承诺结算转换校验与消费血缘追踪
  - 前向消费血缘追踪与前缀垃圾免疫（`check_settlement_liveness`）
    - 第三方同前缀垃圾 live cell + 精确锁 `Output` 诱饵下正常两步结算收口：SLIN-01 [primary] -> SPEC-01, SPEC-06
    - 精确锁下超过单轮分页预算（`> 1000` 笔消费诱饵）跨轮续扫：[not_applicable] — 不符合用例偏好：需在真实 devnet 同精确 58 字节锁上构造超千笔已确认消费诱饵，已核查上游 Rust 单元测试 `resumable_cursor_paginates_across_ticks_with_bounded_budget_until_completed` 与 `block_range_skips_pre_creation_decoy_history` 覆盖
    - 索引器滞后、游标失效报错恢复、链重组游标重置与 `MAX_SETTLEMENT_HOPS` 上限 fail-closed：[not_applicable] — 不符合用例偏好：依赖精确的索引器滞后/RPC 错误/深层重组或 258 跳合成链注入，已核查上游 Rust 单元测试 `dead_outpoint_with_unindexed_spending_tx_fails_closed`、`reorg_or_stale_cursor_resets_to_first_outpoint_and_recovers`、`rpc_error_on_cached_after_cursor_clears_cursor_and_recovers`、`max_real_256_hop_chain_succeeds`、`exceeding_max_settlement_hops_fails_closed` 覆盖
    - 单通道并发单飞锁（`ShutdownSettlementCheckTracker`）与异常退出释放及游标清理：[not_applicable] — 纯内存并发守卫逻辑，黑盒无独立可观察入口，已核查上游 Rust 单元测试 `shutdown_settlement_tracker_enforces_single_flight_and_releases_on_drop_or_panic` 覆盖
  - 终态判定、伪造 `output[0]` 防护与多输入 witness 索引
    - 双方全额结清终态 + 非零输入索引（`input[1]`）原像提取 + 伪造精确 `next_hash` 同前缀 `output[0]`：SLIN-05 [primary] -> SPEC-02, SPEC-05
    - 同笔终态交易内显式解锁 `P1` 同时跳过未解锁 `P2`（需被害方在尚有未过期发出 TLC 时提前结清己方余额）：[not_applicable] — 未修改诚实 `fnn` 在 `pending_tlcs_count > 0` 时拒签己方余额结算（`actor.rs:2980`），公开黑盒无法驱动诚实被害方构造带未过期发出 TLC 的半结清态，已核查上游 Rust 单元测试 `process_watched_settlement_tx_records_terminal_settlement_even_with_spoofed_output0_and_preserves_preimage` 覆盖
    - 真实惩罚撤销交易（`witness[16]=0x00`）+ 链上第三方同前缀垃圾 live cell + 诚实方重启后收口：SLIN-03 [primary] -> SPEC-03, SPEC-01
    - 惩罚撤销交易自身携带伪造同前缀 `output[0]` 与截断撤销 witness 拒收：[not_applicable] — 公开接口无法取得承诺号对应撤销聚合私钥以改写惩罚交易 `output[0]`，截断 witness 会被 CKB 链上共识拒收；已核查上游 Rust 单元测试 `revocation_spending_first_outpoint_returns_false_and_short_revocation_fails_closed` 与 `non_terminal_successor_validation_rejects_mismatched_hash_flag_type_capacity_udt` 覆盖
    - 非法 `with_preimage` 标志、重复/乱序 HTLC 索引、非零 `unlock_count` 字节与非法 CKB 容量守恒：[not_applicable] — 违反合约规则的交易无法在真实 CKB 共识上链，非零 `unlock_count` 字节变体属 witness 编码细微边界，已核查上游 Rust 单元测试 `non_zero_unlock_count_byte_need_not_match_unlocks_len` 与 `non_terminal_successor_validation_rejects_mismatched_hash_flag_type_capacity_udt` 覆盖
  - 代币通道 `new_amount == 0` 后续单元格与预留 CKB 保护
    - 单边 `300/0 UDT` 通道合法 0-UDT 后续 `output[0]`（未结清方预留 CKB）+ 中途重启恢复与收口：SLIN-02 [primary] -> SPEC-04, SPEC-05
    - 单边 UDT 通道 `new_amount == 0` 时伪造错误哈希 `output[0]` 归类为终态并保留原像：SLIN-06 [primary] -> SPEC-04, SPEC-02
    - 全在途 UDT HTLC 解锁归零且从有效 0-UDT 后续 `output[0]` 富余 CKB 扣除矿工费时的质押 CKB 回收与收口：[not_applicable] — 已由 [reviews/watch_tower/udt-zero-successor-fee-deducted.md](watch_tower/udt-zero-successor-fee-deducted.md)（`UDT-ZERO-01`、`UDT-ZERO-02`，合入 `nervosnetwork/fiber-py-integration-test#195`）完整覆盖，本文档去重不重复维护
    - 代币通道 `new_amount == 0` 时错类型脚本、非零 UDT 数据、短 UDT 数据、缺失 `output[0]` 或 `unlock_amount > amount` 欠额拦截：[not_applicable] — 真实链上伪造错误哈希 `output[0]` 路径已由上方同组用例覆盖，其余字段级单点变体与欠额拦截已核查上游 Rust 单元测试 `udt_zero_remaining_amount_with_valid_successor_tracks_reserved_ckb_cell`、`udt_zero_remaining_amount_htlc_unlock_with_fee_deducted_tracks_reserved_ckb_cell`、`test_udt_settlement_rejects_unlock_exceeding_remaining_input_amount`（`nervosnetwork/fiber#1941`）覆盖
  - 节点与瞭望塔中途重启恢复及多跳交错
    - 多跳双 TLC 部分结清（第一跳原像领取后索引重排）中途重启中继 + 链上垃圾 cell + 上游双笔对账与余额守恒：SLIN-04 [primary] -> SPEC-05, SPEC-01
    - 0-UDT 后续单元格生成后对端重启重建追踪：SLIN-02 [ref] -> SPEC-05
    - 终态伪造 `output[0]` 确认后被害方重启收口：SLIN-05 [ref] -> SPEC-05
    - 撤销确认后诚实方重启收口：SLIN-03 [ref] -> SPEC-05
  - 新旧版本兼容性与原地升级
    - 旧版 + 新版混跑 CKB（含 HTLC）与单边 `300/0 UDT` 通道双向强关结算互通：SLIN-07 [primary] -> SPEC-07
    - 旧版因同前缀垃圾 cell 卡在 `WAITING_ONCHAIN_SETTLEMENT` 后保留数据目录原地升级新版解卡：SLIN-08 [primary] -> SPEC-08, SPEC-01
    - CKB `v0.210.0` `get_transactions(Exact, Asc, group_by_transaction=true, block_range=[created_block, i64::MAX])` 索引查询兼容：SLIN-01 [ref] -> SPEC-06
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：前向消费血缘追踪免疫第三方同前缀垃圾单元格
- Condition: 已强关通道处于 `Closed(WAITING_ONCHAIN_SETTLEMENT)`，链上存在第三方铸造的、共享该通道初始承诺锁前 36 字节的 `commitment-lock` live cell（及/或精确锁脚本上的无关 `Output` 诱饵交易）；真实承诺 UTXO 链按正常结算或撤销完成消费。
- Expected: 节点的关闭结算检查沿 `OutPoint(shutdown_tx_hash, 0)` 按精确锁脚本前向追踪真实消费交易，忽略无关的同前缀垃圾 live cell 与非消费 `Output` 记录；真实承诺链尚有合法 live 后续单元格时保持 `WAITING_ONCHAIN_SETTLEMENT`，真实承诺链到达终态或撤销后发出结算完成事件并清除 `WAITING_ONCHAIN_SETTLEMENT` 标志。
- Observable: 链上垃圾 cell 保持 `live`，双方 `list_channels(include_closed=true)` 在真实承诺链结束后 `420s` 内由 `Closed / WAITING_ONCHAIN_SETTLEMENT` 转为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`，且双端余额精确守恒。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/ckb/settlement.rs:543-825`, `crates/fiber-lib/src/fiber/network.rs:5732-5767`)。
- Source: explicit
- Testing: required

### SPEC-02：终态结算忽略伪造 `output[0]` 并准确对账全部在途 TLC
- Condition: 一笔已确认的承诺结算交易通过真实输入索引（含 `input_idx > 0`）消费当前被监控的承诺单元格，并满足终态条件（`two_parties_all_settled == true`，或 CKB 通道 `new_amount == 0`，或 UDT 通道 `new_amount == 0` 且 `output[0]` 不满足完整后续不变量），即使该交易的 `output[0]` 携带伪造的同前缀 `commitment-lock`（含精确下一状态哈希与 `0x01` 标志）。
- Expected: 瞭望塔与关闭结算检查均将该交易归类为 `Terminal`，绝不把伪造的 `output[0]` 加入后续追踪集合；对于该交易中显式带原像解锁的 TLC 保留其原像证明并向上游转发结清，对于该交易中未显式解锁的其余待决 TLC 统一记录无原像终态结算并向上游回传失败，且关闭结算检查随后将通道收口为 `Closed`。
- Observable: 伪造 `output[0]` 保持 `live` 且未被被害方瞭望塔尝试消费；上游已揭露原像的付款变为 `Success`，未揭露原像的剩余付款变为 `Failed` 且资金退回付款方；被害方通道在 `420s` 内清除 `WAITING_ONCHAIN_SETTLEMENT`。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/ckb/settlement.rs:352-526`, `crates/fiber-lib/src/watchtower/actor.rs:2298-2505`) 与 `commitment-lock/src/main.rs:505-565`。
- Source: explicit
- Testing: required

### SPEC-03：惩罚撤销交易结束承诺链并完成诚实方收口
- Condition: 对端广播已撤销的旧承诺交易，诚实方瞭望塔广播并确认合法惩罚撤销交易（`witness[16] == 0x00`、长度 121 字节）消费初始承诺输出；链上同时存在同前缀垃圾 live cell。
- Expected: 关闭结算检查将惩罚撤销交易归类为 `Revocation`（`Completed`），诚实方收齐扣除矿工费后的全部通道资金并清除 `WAITING_ONCHAIN_SETTLEMENT` 标志，不因垃圾 cell 卡死；按作恶节点缺陷判定规则，仅校验诚实方资金安全与状态机。
- Observable: 诚实方链上余额净增精确等于 `funding_cap - fee_commit - fee_rev`，`rev_tx` 全部输出归属诚实方钱包；诚实方 `list_channels(include_closed=true)` 在 `420s` 内清除 `WAITING_ONCHAIN_SETTLEMENT`（重启后保持一致）。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/ckb/settlement.rs:370-376, 803-806`, `crates/fiber-lib/src/watchtower/actor.rs:2339-2345`) 与 `AGENTS.md` 作恶节点缺陷判定规则。
- Source: explicit
- Testing: required

### SPEC-04：代币通道 `new_amount == 0` 严格区分合法 0-UDT 后续与伪造输出
- Condition: UDT 通道强关后，某方结算或全在途 HTLC 解锁耗尽全部代币使 `new_amount == 0` 但另一方结算公钥仍非零（`!two_parties_all_settled`）。（a）产生有效 0-UDT 后续 `output[0]` 携带精确下一状态哈希、`args[56]==0x01`、一致的 UDT 类型脚本、`0u128` UDT 数据及未结清方预留 CKB（含全在途 HTLC 解锁从富余 CKB 扣除少量矿工费的情形）；（b）在 `output[0]` 放入错误状态哈希的伪造同前缀 0-UDT cell。
- Expected: 情况（a）归类为 `Successor`：未结清方瞭望塔继续追踪 `output[0]` 并在延迟满足后通过 `0xFE`/`0xFF` 找回全部预留 CKB，且双端关闭检查在 `output[0]` 仍 `live` 时保持 `WAITING_ONCHAIN_SETTLEMENT`，直至后续结算完成后才收口；情况（b）归类为 `Terminal`：不追踪伪造 `output[0]`，保留同笔交易原像证明并收口通道。
- Observable: 情况（a）未结清方链上收回全部预留 CKB（精确到 Shannon），`output[0]` 存活期间保持 `WAITING_ONCHAIN_SETTLEMENT`，终态结算确认后 `420s` 内收口；情况（b）伪造 `output[0]` 保持 `live`、上游原像付款变为 `Success`、被害方 `420s` 内收口。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/ckb/settlement.rs:451-525`, `crates/fiber-lib/src/watchtower/actor.rs:3398-3402`) 与 [Fiber PR #1941](https://github.com/nervosnetwork/fiber/pull/1941) (`crates/fiber-lib/src/ckb/settlement.rs:497-506`)。
- Source: explicit
- Testing: required

### SPEC-05：节点与瞭望塔在结算中途任意阶段重启后准确重建血缘
- Condition: 通道强关后处于部分 HTLC 结清（存活后续单元格）、0-UDT 后续单元格存活、终态伪造 `output[0]` 已确认或惩罚撤销已确认等任一中间/终态阶段，节点停止并重新启动。
- Expected: 瞭望塔每次扫描从初始承诺输出重放已确认结算交易并经严格转换校验重建精确的 `watched_outpoints` 与剩余 TLC 映射，不丢失后续单元格追踪、不复燃已忽略的伪造 `output[0]`；关闭检查从初始承诺输出重新前向游走并收敛至正确的 live 或 `Completed` 状态。
- Observable: 重启后部分结算与 0-UDT 后续单元格均由瞭望塔自动继续结清、资金精确守恒，已终态/已撤销通道在重启后不再发多余交易并于 `420s` 内完成收口。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/watchtower/actor.rs:1537-1653`, `crates/fiber-lib/src/ckb/settlement.rs:679-702`)。
- Source: explicit
- Testing: required

### SPEC-06：精确锁分页查询兼容 CKB `v0.210.0` 索引器
- Condition: 节点连接真实 CKB `v0.210.0` 节点执行关闭结算检查，发送 `get_transactions(SearchMode::Exact, Order::Asc, group_by_transaction=true, block_range=[created_block, i64::MAX])`。
- Expected: CKB `v0.210.0` 正常返回分组后的交易索引结果，不报参数或整数范围错误；节点正确过滤 `CellType::Input` 并定位唯一消费指定 `OutPoint` 的已确认交易与精确输入索引。
- Observable: 真实 CKB `v0.210.0` 下节点日志无 `get_transactions` RPC 错误，且含精确锁 `Output` 诱饵时仍正确收敛至 `Closed`。
- Basis: [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) (`crates/fiber-lib/src/ckb/settlement.rs:551-624`, `crates/fiber-lib/src/ckb/client.rs:316-328`)。
- Source: explicit
- Testing: required

### SPEC-07：新旧版本节点混跑结算互通
- Condition: 未含 `#1852` 的旧版 `fnn` 与包含 `#1852` 的新版 `fnn` 互通运行 CKB（含在途 HTLC）及单边 `300/0 UDT` 通道，并由任一方向发起强制关闭与多步结算。
- Expected: 因 `#1852` 不改变 P2P 协议、链上承诺格式或持久化结构，双方均能正常识别并续接对方生成的合法结算交易（含 0-UDT 后续单元格），无断连、误判失败或资金滞留。
- Observable: 双端 CKB 与 UDT 实收净额均与通道最终承诺精确守恒，且双方通道均在 `420s` 内收口为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`。
- Basis: `AGENTS.md` 新旧版本节点兼容性必查要求与 [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852) diff 分析。
- Source: explicit
- Testing: required

### SPEC-08：卡在等待结算的旧版数据目录原地升级新版自动解卡
- Condition: 旧版 `fnn` 因链上第三方同前缀垃圾 live cell 在所有真实结算完成后持续卡在 `Closed(WAITING_ONCHAIN_SETTLEMENT)`；停止旧版节点后保留原数据目录原地启动新版 `fnn`。
- Expected: 新版 `fnn` 零迁移报错打开旧数据目录；在新版首个 `CheckChannelsShutdown` 周期（`~300s`）内通过前向血缘追踪确认真实承诺链已终结，自动清除 `WAITING_ONCHAIN_SETTLEMENT` 收口为 `Closed`，不影响其他通道。
- Observable: 旧版等待 `> 330s` 仍含 `WAITING_ONCHAIN_SETTLEMENT`；原地升级新版后进程健康无 DB 报错，垃圾 cell 仍为 `live`，原通道在 `420s` 内转为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`。
- Basis: `AGENTS.md` 升级路径与新旧版本兼容性要求及 [Fiber PR #1852](https://github.com/nervosnetwork/fiber/pull/1852)。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期（Oracle）**：
  - 链上转换合法性与资金守恒：不依赖被测节点自身 RPC 余额汇总，而是直接通过 CKB RPC（`get_transaction`、`get_live_cell`、`get_cells`）按输入/输出独立核对每笔结算与撤销交易的输入来源、输出锁脚本、UDT 数量（小端 `u128`）、交易手续费以及各方钱包净余额变化（精确到 Shannon / UDT 最小单位），并独立校验 `commitment-lock` `args`（58 字节、前 36 字节前缀、状态标志 `args[56]`、feature 字节 `args[57]`）。
  - 通道与付款终态：同时独立查询操作方、对端与多跳上游各自节点的 `list_channels(include_closed=true)`、`get_payment`、`get_invoice`，确认“链上已终结”与“所有诚实节点状态机均已收口且无残余挂起付款”一致。
- **实际入口与观察**：全部通过未修改的 `release` `fnn` 公开 JSON-RPC、P2P 网络、真实 CKB `v0.210.0` devnet 交易广播/出块、以及进程启停与数据目录升级驱动；对抗用例（`SLIN-01`、`SLIN-03`、`SLIN-05`、`SLIN-06`、`SLIN-08`）通过独立钱包或测试侧外部签名对端向真实 CKB devnet 广播共识合法的垃圾/伪造输出交易，再从被测节点公开接口和链上状态双向观察。
- **证明边界**：真实节点黑盒回归层（真实 CKB-VM `commitment-lock` 合约执行 + 真实 `release` `fnn` 进程与 RocksDB 持久化 + 真实 CKB `v0.210.0` 索引器）；无法通过公开黑盒稳定触发的内部机制（超千笔诱饵分页预算、索引器滞后/游标 RPC 报错/重组重置、单飞并发守卫 panic 释放、258 跳上限、WASM 编译）明确划归上游 Rust 单元测试层验证。
