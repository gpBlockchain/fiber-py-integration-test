# 代币通道在途解锁归零且扣减手续费后的合法后续单元追踪用例

## 导读

- **这个改动要做什么**：修复代币通道在强制关闭后，一笔链上在途付款解锁恰好把通道剩余代币清零、同时从后续承诺单元格的富余本币容量中扣除了少量矿工费时，诚实节点将该合法后续单元格误判为终态的问题。修复后，只要该后续单元格仍完整满足锁脚本、代币类型脚本与零代币数量校验，节点就会继续追踪并自动帮未结清方取回预留本币，同时维持正确的通道关闭等待状态。
- **行为变化**：改动前（含通道结算血缘校验之后的开发分支版本）→ 双向代币通道内全部代币都锁在在途付款中、双方未结代币余额均为零且各自保有约 181 CKB 预留本币时，强关后若外部钱包或第三方瞭望塔在解锁该笔在途付款并使剩余代币归零的链上交易中，从合法零代币后续单元格的富余本币里扣除了哪怕 1,000 Shannon 矿工费，诚实节点会把它误判为终态，放弃追踪该后续单元格（未结清方实收 0 CKB，约 362 CKB 滞留链上），并且关闭检查会提前清除等待链上结算标志。改动后（本次修复及之后版本）→ 诚实节点继续将该扣减手续费后的合法零代币后续单元格识别为有效后续输出：瞭望塔跨重启也能自动追踪并广播己方余额结算交易精确取回预留本币，多跳场景下正常转发已揭露原像结清上游付款，关闭结算检查在该后续单元格仍存活期间不会提前结束，待双方都结清后才清除等待链上结算标志。本改动不改变节点间 P2P 协议、RPC 接口、持久化存储结构或本节点向外构造结算交易时的容量守恒要求，新旧版本节点混跑与原地升级均平滑兼容。
- **最怕出什么问题**：扣减少量或整笔矿工费后的合法零代币后续单元格仍被误判为终态，导致未结清方约 181 CKB 预留本币永久滞留链上无人领取；关闭结算检查在合法零代币后续单元格仍存活时提前报告完成并静默清除等待链上结算标志；多跳在途付款的原像无法从非零输入索引准确提取并结清上游；或者节点在零代币后续单元格生成后重启时无法重建追踪关系；放宽零代币时的容量相等校验后，误放行剩余代币仍大于零时的非法容量扣减。
- **能测到什么**：在本地独立 CKB devnet（`v0.210.0`）上使用未修改的 `release` 节点、公开 RPC 与 P2P 接口、以及借助对端公开 `standalone_watchtower_rpc_url` 载荷与 `ckb-cli` 构造的共识合法链上在途解锁交易，可黑盒端到端覆盖：三跳代币通道 100% 余额在途强关后，由非零输入索引解锁原像归零并从合法零代币后续单元格扣减 1,000 Shannon 矿工费，验证重启恢复、上游原像转发与精确资金守恒、诚实方瞭望塔自动领回预留本币及终态收口；两跳代币通道 100% 余额在途强关后，从合法零代币后续单元格扣减 0.001 CKB 整笔矿工费，在诚实方钱包暂缺矿工费单元格（已完成在途原像对账但尚未发出第二跳结算）的状态下跨越完整一轮 300 秒关闭检查周期，确认关闭检查持续保持等待链上结算不提前收口，再向诚实方钱包补充矿工费单元格后自动完成预留本币回收与最终收口。
- **测不到的**：
  - 剩余代币大于零（`new_amount > 0`）的在途解锁强行扣减后续单元格容量：真实 CKB 共识下已部署承诺锁合约会直接拒绝此类交易上链，无法在真实链上构造已确认输入；已核查上游 Rust 单元测试 `udt_zero_remaining_amount_htlc_unlock_with_fee_deducted_tracks_reserved_ckb_cell` 中的 `new_amount > 0` 护栏断言覆盖。
  - 代币归零且双方未全结清时缺失 `output[0]`、错误代币类型脚本、非零代币数量或过短代币数据等逐字段非法变体：属单点字段级解析分支；已核查上游 Rust 单元测试 `udt_zero_remaining_amount_with_valid_successor_tracks_reserved_ckb_cell` 逐项覆盖。
  - 构造结算交易时解锁代币额超过输入单元格剩余代币的防下溢截断与发前校验拦截：诚实节点正常通道状态不会产生余额小于待解锁额的承诺单元格，需构造合成输入触发；已核查上游 Rust 单元测试 `test_udt_settlement_rejects_unlock_exceeding_remaining_input_amount` 覆盖。

依据：[nervosnetwork/fiber#1941](https://github.com/nervosnetwork/fiber/pull/1941)（HEAD `40bca13d02315bae7505dbbc142a8a8d09b007cd`，对比合并前基准 `20c8f4a`）、[nervosnetwork/fiber#1852](https://github.com/nervosnetwork/fiber/pull/1852) 与 `nervosnetwork/fiber-scripts` `contracts/commitment-lock/src/main.rs`。**说明：本评审文档未执行独立 B 评审（independent B review），按验收流程完成实节点红绿验证后交接人工复核。**

## 需要你决定

- 无

## 用例

公共约定：
- **环境与角色**：本地独立 CKB devnet（`v0.210.0`），全量使用未修改的 `release` 构型 `fnn`（`FiberConfigPath.CURRENT_DEV`，无需额外环境变量）。所有通道账户使用独立非矿工钱包出资以精确到 Shannon 与代币最小单位对账；被测节点 `victim` 保持黑盒未修改，对端 `peer` 开启公开 `standalone_watchtower_rpc_url`（由 `WatchtowerRpcRecorder` 记录其自身公开瞭望塔载荷）并关闭内置瞭望塔，以便测试侧借助 `ckb-cli util sign-message` 构造外部钱包/第三方瞭望塔发出的共识合法链上在途解锁交易（从合法 0-UDT 后续单元格富余本币扣除少量或整笔矿工费）。
- **耗时与等待窗口**：`release` `fnn` 的 `CHECK_CHANNELS_SHUTDOWN_INTERVAL` 为编译期固定 `300s` 且启动后不立即触发；强关发起方（`UNCOOPERATIVE_LOCAL`）在结算完成后于首轮 `~300s` 周期清除 `WAITING_ONCHAIN_SETTLEMENT`（等待窗口 `420s`）。`UDT-ZERO-01` 预计耗时 6–7 分钟；`UDT-ZERO-02` 包含一轮 `325s` 存活期间不提前收口观察窗口与终态收口窗口，预计耗时 11–12 分钟。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `UDT-ZERO-01` | - [x] 搭建三跳 `payer <-> victim <-> peer` 代币通道，其中 `victim <-> peer` 全部 `300 UDT` 均锁定在一笔经 `victim` 发往 `peer` 的在途持单付款中（双方未结代币余额均为 `0`，各自保有预留本币）；`victim` 强关 `victim <-> peer` 确认后暂停双端并推进 epoch；外部交易（承诺单元格位于 `input[1]`）仅解锁该在途付款（附真实原像）使剩余代币归零，同时从合法 0-UDT 后续单元格 `output[0]` 扣除 `1,000 Shannon` 矿工费；交易确认后重启 `victim` 并重连 `payer`，待 `victim` 自动完成己方余额结算后再由 `peer` 结清最后一份预留本币，等待关闭收口（预计 6–7 分钟） | **链上与双端余额**：第一跳交易被 CKB 共识接受且 `output[0]` 携带精确下一状态哈希、`args[56]=0x01`、一致的代币类型脚本、`0 UDT` 与 `commit_cap - 1,000` 容量；`victim` 重启后重放第一跳提取原像并识别有效后续输出，自动广播第二跳结算交易为 `peer` 保留合法 0-UDT 后续单元格并精确收回自身预留本币（`(commit_cap - 1,000) - step2_out0_cap - step2_fee`，精确到 Shannon），`peer` 第三跳精确收回 `step2_out0_cap - fee` 与 `300 UDT`。**多跳上游与通道状态**：`payer` 付款变为 `Success` 且原像匹配、`payer <-> victim` 保持 `ChannelReady` 并精确扣款；`step2` 存活期间 `victim` 保持 `WAITING_ONCHAIN_SETTLEMENT`，第三跳确认后 `victim` 在 `420s` 内清除该标志收口为 `Closed` | 全部代币在途的通道在第一跳解锁归零并从后续承诺单元格扣除少量矿工费时，被测节点误判为终态导致未结清方约 181 CKB 预留本币永久滞留链上，或非零输入索引下重启后丢失原像转发与后续追踪 | P0 |
| `UDT-ZERO-02` | - [x] 搭建两跳 `victim <-> peer` 代币通道，全部 `300 UDT` 锁定在 `victim` 发往 `peer` 的在途持单付款中；`victim` 强关确认进入 `Closed(WAITING_ONCHAIN_SETTLEMENT)` 后暂停双端、转空 `victim` 钱包纯本币手续费单元格并推进 epoch；外部交易（承诺单元格位于 `input[0]`）仅解锁该在途付款（附真实原像）使剩余代币归零，并直接从合法 0-UDT 后续单元格 `output[0]` 扣除整笔 `100,000 Shannon`（`0.001 CKB`）矿工费；重启默认配置的 `victim`，先确认其已通过链上原像将付款对账为 `Success` 但因暂缺矿工费单元格而使 `step1_tx:0` 保持 `live`，并等待完整一轮关闭检查周期（`325s`）；随后向 `victim` 钱包补充 `300 CKB` 手续费单元格以自动完成己方结算，再由 `peer` 完成最终结算并等待关闭收口（预计 11–12 分钟） | **存活期间不提前收口**：在付款已对账为 `Success` 且 `step1_tx:0`（容量 `commit_cap - 100,000`、`0 UDT`）保持 `live` 并跨越超过 `325s` 关闭检查周期后，`victim` 的 `list_channels(include_closed=true)` 仍保持 `Closed / WAITING_ONCHAIN_SETTLEMENT`，绝不提前误报完成。**补费回收与最终收口**：向 `victim` 钱包补充 `300 CKB` 后，无需重启其瞭望塔即自动广播第二跳结算交易精确取回 `300 CKB + (commit_cap - 100,000) - step2_out0_cap - step2_fee`（精确到 Shannon），`peer` 第三跳精确取回 `step2_out0_cap - fee` 与 `300 UDT`，且 `victim` 在第三跳确认后 `420s` 内清除 `WAITING_ONCHAIN_SETTLEMENT` 收口为 `Closed` | 关闭结算活性检查将扣减手续费的合法 0-UDT 在途解锁后续单元格误判为已终结，在约 362 CKB 仍未领取时静默清除 `WAITING_ONCHAIN_SETTLEMENT`；或用户钱包暂缺矿工费随后补费时瞭望塔无法继续从扣费后的 0-UDT 后续单元格取回预留本币 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 代币通道在途解锁归零且扣减手续费后的合法后续单元追踪
  - 瞭望塔追踪、多跳原像转发与重启后预留本币回收
    - 三跳 100% 在途 UDT 通道：非零输入索引（`input[1]`）原像解锁归零并扣减 `1,000 Shannon` 矿工费 -> 重启恢复追踪、转发原像、精确收回预留本币并最终收口：UDT-ZERO-01 [primary] -> SPEC-01, SPEC-02
  - 关闭结算活性检查在合法 0-UDT 后续存活期间不提前收口
    - 两跳 100% 在途 UDT 通道：`input[0]` 原像解锁归零并扣减 `0.001 CKB` 整笔矿工费 -> 钱包暂缺手续费单元格且原像已对账 `Success` 下跨 325 秒关闭检查周期保持 `WAITING_ONCHAIN_SETTLEMENT` -> 补费后自动取回预留本币并最终收口：UDT-ZERO-02 [primary] -> SPEC-02, SPEC-01
  - 护栏与单元层边界（黑盒共识/单测覆盖项）
    - 剩余代币仍大于零（`new_amount > 0`）的在途解锁扣减后续单元格容量：[not_applicable] — 不符合用例偏好：真实 CKB 已部署 `commitment-lock` 合约会直接拒绝此类交易上链，已核查上游 Rust 单元测试 `udt_zero_remaining_amount_htlc_unlock_with_fee_deducted_tracks_reserved_ckb_cell` 护栏断言覆盖
    - 代币归零且双方未全结清时缺失 `output[0]`、错代币类型、非零代币数量、过短代币数据变体：[not_applicable] — 属字段级解析单元变体，已核查上游 Rust 单元测试 `udt_zero_remaining_amount_with_valid_successor_tracks_reserved_ckb_cell` 逐项覆盖
    - 解锁代币额大于承诺输入剩余代币时的防下溢截断与发前不变量拦截：[not_applicable] — 正常诚实通道不会出现承诺输入余额小于待解锁额的链上单元格，已核查上游 Rust 单元测试 `test_udt_settlement_rejects_unlock_exceeding_remaining_input_amount` 覆盖
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：扣减手续费的合法 0-UDT 在途解锁后续单元格须继续由瞭望塔追踪并回收预留本币
- Condition: UDT 通道强关后，一笔已确认的链上在途付款解锁交易（不含 `0xFE`/`0xFF` 双方余额解锁）将承诺单元格剩余代币降至 `0`（`new_amount == 0` 且双方尚未全部结清），并从后续承诺单元格 `output[0]` 的富余本币容量中扣除了矿工费（`output0.capacity < input.capacity`），但 `output[0]` 仍完整满足承诺锁前缀、精确下一状态哈希、`args[56] == 0x01`、feature 字节、一致的代币类型脚本及 `0` 代币数据约束。
- Expected: 被测节点瞭望塔将该交易归类为有效后续转换而非终态，在继续提取并转发同笔交易中揭露的原像的同时，将 `output[0]` 纳入后续追踪（含重启重放后重建追踪），并自动构建符合发前不变量校验的己方余额结算交易，为对端留出合法 0-UDT 后续单元格且精确取回己方预留本币。
- Observable: 上游多跳原像付款变为 `Success` 且上游通道余额精确守恒；被测节点广播第二跳结算交易消费 `output[0]` 并精确收回 `(step1_out0_cap - step2_out0_cap - step2_fee)` CKB，对端第三跳精确收回 `step2_out0_cap - step3_fee` CKB 与全额 UDT。
- Basis: [nervosnetwork/fiber#1941](https://github.com/nervosnetwork/fiber/pull/1941) (`crates/fiber-lib/src/ckb/settlement.rs:497-506`, `crates/fiber-lib/src/watchtower/actor.rs:2408-2465`) 与 `contracts/commitment-lock/src/main.rs:514-565`。
- Source: explicit
- Testing: required

### SPEC-02：关闭结算活性检查在扣减手续费的合法 0-UDT 后续存活期间不得提前完成
- Condition: 处于 `Closed(WAITING_ONCHAIN_SETTLEMENT)` 的 UDT 通道经历 SPEC-01 所述的扣减手续费 0-UDT 在途解锁交易，产生合法且仍为 `live` 的 0-UDT 后续单元格 `step1_tx:0`；节点经历周期性关闭结算检查，随后双方依次完成剩余两步余额结算使承诺链到达 `two_parties_all_settled` 终态。
- Expected: 只要合法 0-UDT 后续单元格仍处于 `live` 状态（即使其容量低于初始承诺单元格），关闭结算前向追踪返回 `Live` 而非 `Completed`，节点保持 `Closed(WAITING_ONCHAIN_SETTLEMENT)`；直到双方最终余额结算完成且承诺链终结后，节点才发出结算完成事件并清除 `WAITING_ONCHAIN_SETTLEMENT` 标志。
- Observable: 在 `step1_tx:0` 存活并跨越完整一轮 `> 300s` 关闭检查周期后，`list_channels(include_closed=true)` 仍包含 `WAITING_ONCHAIN_SETTLEMENT`；在第二、三跳结算全部确认后 `420s` 内，`list_channels(include_closed=true)` 变为不含 `WAITING_ONCHAIN_SETTLEMENT` 的 `Closed`。
- Basis: [nervosnetwork/fiber#1941](https://github.com/nervosnetwork/fiber/pull/1941) (`crates/fiber-lib/src/ckb/settlement.rs:497-506, 784-806`, `crates/fiber-lib/src/fiber/network.rs:5833-5862`)。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期（Oracle）**：不依赖被测节点自身余额汇总，直接通过 CKB RPC（`get_transaction`、`get_live_cell`、`get_transactions`）独立核对三跳链上交易的输入来源、输出锁脚本（58 字节 `args`、36 字节前缀、`blake160(next_body)`、`args[56]=0x01`、`args[57]=0x01`）、代币类型脚本、小端 `u128` 数量、每笔真实矿工费及三方钱包/通道余额净变化（精确到 Shannon 与代币最小单位），并分别查询上游与被测节点的 `list_channels(include_closed=true)`、`get_payment`、`get_invoice`。
- **实际入口与观察**：通过未修改 `release` `fnn` 公开 JSON-RPC、P2P 网络、进程配置切换/启停、以及真实 CKB `v0.210.0` 共识交易提交与出块驱动全流程；第一跳与第三跳外部交易仅依赖对端公开 `standalone_watchtower_rpc_url` 上报数据与 `ckb-cli util sign-message` 签名，不触碰被测节点私钥或私有状态。
- **证明边界**：真实节点黑盒端到端层（真实 CKB `v0.210.0` 共识 + 已部署 `commitment-lock` / `xUDT` 合约 + 真实 `release` `fnn` 瞭望塔与关闭结算检查 + RocksDB 持久化重启）；合约拒绝上链的 `new_amount > 0` 容量不匹配护栏、零代币非法变体与下溢保护则对应上游 Rust 单元测试层验证。
