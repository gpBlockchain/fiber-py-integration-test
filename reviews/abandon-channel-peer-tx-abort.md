# `abandon_channel` 通知对端中止通道 用例

## 导读

- **这个改动要做什么**：在尚未完成出资的建通道阶段调用放弃通道接口时，除清理本地通道外，还会向对端发送中止通知，让对端同步退出建通道并立即释放预留资金；同时补齐内置 Watchtower 对中止通道的清理，并在放弃入口与中止消息处理中加固不可放弃状态保护。
- **行为变化**：改动前（`v0.10.1`、`v0.11.0-rc2` 及更早版本），调用放弃通道只停本地，不通知对端；外部出资建通道进入承诺签名阶段、尚未提交签名交易时，若发起方放弃，接收方会滞留在等待状态并锁死预留的出资 Cell，按源码实现默认要等到外部出资超时（约 5 分钟，取决于节点配置）或人工放弃才会释放，期间单 Cell 钱包接收方无法接受新的开通道请求。改动后（`v0.11.0-rc3` 起），任一方在可中止阶段放弃都会通知在线对端立即退出并释放预留 Cell，双端分别落盘本地放弃与对端已放弃记录。滚动升级与 `v0.10.1` 混跑时，新版放弃可由旧版平滑中止并释放资金；但若由尚未升级的旧版发起放弃，旧版仍不发通知，新版接收方会滞留并占用 Cell 直到手动放弃或超时（仅放弃方升级后该修复才生效）。
- **最怕出什么问题**：放弃后对端仍滞留等待或预留 Cell 未释放，导致单 Cell 枢纽节点无法接受后续开通道；反向由接收方放弃时发起方未退出；放弃待提交通道误伤同对端已就绪通道或其他钱包正在创建的通道；对端离线时放弃卡死或重连后无法独立清理；已提交外部签名交易后被任一方误放弃；未接受阶段发出的中止消息导致对端误断连或封禁；新旧版本混跑异常。
- **能测到什么**：在真实 `release` 构建节点（`v0.11.0-rc3` 与 `v0.10.1`）和 CKB devnet 上，通过公开 RPC（外部出资开通道、提交签名交易、常规开通道与接受、放弃通道、通道与连接查询、付款）及节点启停，覆盖双端清理、失败原因落盘、单 Cell 负向对照与释放、多钱包/多通道隔离、离线重连恢复、已提交拒弃与新旧混跑。
- **测不到的**：① 内置 Watchtower 清理中止通道条目无公开列表接口枚举内部监控表，已核查上游在二进制测试中新增专门单测覆盖该事件转发；② 备份恢复隔离通道在真实节点上因出资交易已确认，改前改后均被拒绝（仅报错文案略变），且与出资交易已确认后的内部竞态保护分支一样，不维护进本仓库长期黑盒回归（必要时仅可在本地跑一次性单测作补充验证）。

依据：[Fiber PR #1887](https://github.com/nervosnetwork/fiber/pull/1887)（合并提交 `5a890875`）、[Fiber issue #1878](https://github.com/nervosnetwork/fiber/issues/1878)，目标版本 `v0.11.0-rc3`（`6867d81a`），兼容基线 `v0.10.1`（`d9b6bbd`）；外部出资默认约 5 分钟超时结论来自源码核对（本批用例统一设为 >= 3600 秒以隔离超时干扰，不单独实测默认 5 分钟超时）；`ABANDON-01`～`09` 均已完成自动化映射与本地实跑收口。

## 需要你决定

无

## 用例

公共约定：除 `ABANDON-07`～`09` 使用 `CURRENT_DEV`（`>= v0.11.0-rc3`）与精确 `0.10.1` 混跑外，其余均使用 `CURRENT_DEV`（`release` 构型）+ `ckb 0.210.0`。所有外部出资节点（含 `v0.10.1`）均显式配置 `external_funding_timeout_seconds >= 3600`（并保持长 `funding_timeout_seconds`），对端清理轮询上限 `<= 30s`，确保清理来自 `TxAbort` 而非约 5 分钟默认超时。单 Cell 接收方通过单笔转账准备仅含单枚 180 CKB Cell 的钱包（满足 `DEFAULT_MIN_DEPOSIT_CKB = 100 CKB` + 80 CKB 找零，但单 UTXO 且总容量 < 200 CKB，无法同时支撑两条并发通道）。异步清理屏障：在线双向中止场景（`ABANDON-01`～`03`、`07`、`08`）调用 `abandon_channel` 返回后，先轮询等待目标 `channel_id` 从双端 `list_channels({"include_closed": True})` 消失，再尝试提交旧交易或复开，并通过双端 `list_channels({"only_pending": True})` 核对 `Closed/FUNDING_ABORTED` 落盘原因——操作方含 `"Channel was abandoned"`、对端含 `"Channel abandoned"`；单端或残留场景（`ABANDON-04` 对端离线、`ABANDON-05` 未接受阶段、`ABANDON-09` `v0.10.1` 旧版不发 `TxAbort`）仅在放弃方验证本地清理与 `"Channel was abandoned"`，对端残留由对应步骤单独核对。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `ABANDON-01` | - [x] 单 Cell（180 CKB）接收方与发起方开外部出资通道 A 达 `SigningCommitment`（未提交）；先未放弃再试开通道 B 作负向对照；随后放弃通道 A（等清理 <=30s、验旧提交被拒且接收方再调 `abandon_channel` 报错），再开通道 C 达 `SigningCommitment` 后放弃并等清理（同验旧提交与接收方重复放弃报错）；最后开通道 D 签名提交、出块并付 1 CKB（约 2 分钟） | 放弃 A 前试开 B 失败且 A 仍停在 `SigningCommitment`；A/C 放弃后发起方落盘 `"Channel was abandoned"` 且旧提交报通道不存在，接收方 <=30s 退出、落盘含 `"Received TxAbort from peer"` 与 `"Channel abandoned"`、再调 `abandon_channel` 报错（不锁具体文案）并释放单 Cell；D 达 `ChannelReady`，1 CKB 实付后双端余额精确变化 -1 / +1 CKB | 发起方放弃后接收方滞留 `SigningCommitment` 并锁死预留 Cell 至外部出资超时（#1878），或被动清理后重复放弃影响复开 | P0 |
| `ABANDON-02` | - [x] 单 Cell（180 CKB）接收方与发起方开外部出资通道进入 `SigningCommitment`（未提交）；接收方调用 `abandon_channel`，等双端通道从 `include_closed` 消失（<=30s）后，发起方尝试提交旧签名交易并再调 `abandon_channel`，再立即重新开外部出资通道至就绪（约 1.5–2 分钟） | 接收方落盘 `"Channel was abandoned"` 且单 Cell 释放；发起方 <=30s 退出、落盘含 `"Received TxAbort from peer"` 与 `"Channel abandoned"`、提交旧交易报通道不存在且再调 `abandon_channel` 报错（不锁具体文案）；随后新开通道正常达到 `ChannelReady` | 接收方主动放弃时发起方未收到通知、滞留待提交状态，或被动清理后重复放弃影响复开、接收方 Cell 未释放 | P0 |
| `ABANDON-03` | - [x] Hub 接收方 B 已与发起方 A 建好 `ChannelReady` 常规通道（记录双端余额）且钱包有多枚 Cell；A 与另一发起方 C 分别向 B 开外部出资通道进入 `SigningCommitment`；A 放弃通道并等清理（<=30s）后，暂停出块并由 C 提交签名交易停在交易池未确认，在并发窗口内 A 经原常规通道付 B 1 CKB 并结清余额，最后恢复出块确认 C 的通道至就绪（约 2 分钟） | 仅 A 的待提交通道双端中止清理（B 落盘 `"Channel abandoned"`）；C 出资停池未确认期间 A 与 B 原常规通道状态不变且 1 CKB 实付后双端余额精确变化 -1 / +1 CKB；恢复出块后 C 与 B 的外部出资通道正常达 `ChannelReady` | 放弃待提交通道误伤同对端健康通道，或影响 Hub 正在处理的其他钱包开通道 | P1 |
| `ABANDON-04` | - [x] 用 `start_new_fiber` 新起从未被发起方连入的接收方并出站连向发起方；外部出资通道达 `SigningCommitment` 后停接收方，离线期间发起方放弃并等清理；重启接收方出站重连，在 5 分钟重连超时前核对残留状态并手动放弃，再新建通道至就绪（约 2 分钟） | 发起方离线放弃正常返回并清理本地通道不卡死；接收方重启重连后仍见旧通道停在 `SigningCommitment` 且不误完成，手动放弃后可独立清理且发起方不断连、不封禁；随后新开通道达 `ChannelReady` | 对端离线时放弃报错卡死，或对端重连后残留通道无法手动清理、清理时触发对端误断连 | P1 |
| `ABANDON-05` | - [x] 在已接入 CI 的 `TestTemporaryChannelId`（关闭自动接受，阈值 101 CKB）中，发起方以 100 CKB 开通道停在未接受 `NegotiatingFunding` 后调用 `abandon_channel` 并等本地清理；观察并记录接收方对残留请求调用 `accept_channel` 的结果，检查双端会话不断连并新开通道经 `accept_channel` 至就绪（约 1 分钟） | 发起方 30s 内本地清理并落盘 `"Channel was abandoned"`，双端原 TCP 会话不中断不封禁，发起方不复活旧通道，新开通道经 `accept_channel` 达 `ChannelReady`（实测现状、非契约：`v0.11.0-rc3` 上接收方对旧 `temporary_channel_id` 调 `accept_channel` 会生成停留在 `NegotiatingFunding` 的 0 余额本地通道，自动不锁死该结果） | 未接受阶段放弃发出的 `TxAbort` 导致对端误断连或封禁 | P1 |
| `ABANDON-06` | - [x] 外部出资通道进入 `SigningCommitment` 后，暂停后台 miner 并由发起方调用 `submit_signed_funding_tx` 使交易停在交易池；等接收方进入 `AwaitingChannelReady` 且确认交易在交易池未确认后，分别在发起方与接收方调用 `abandon_channel`，随后恢复出块确认（约 1 分钟） | 发起方报错拒绝（提示已释放签名外部出资交易不可放弃），接收方报错拒绝（提示处于 `AwaitingChannelReady` 不可放弃）；双方通道均未中止，出块后正常达到 `ChannelReady` | 已提交外部签名出资交易后仍被任一方误放弃，导致链上资金与通道状态失步 | P1 |
| `ABANDON-07` | - [x] 新旧混跑①：`CURRENT_DEV` 发起方与 `v0.10.1` 单 Cell（180 CKB）接收方开外部出资通道进入 `SigningCommitment`；先未放弃再开通道 #2 作负向对照，再由新版发起方放弃、等双端清理（<=30s）后立即复开至就绪（约 2 分钟） | 放弃前通道 #2 失败；放弃后新版落盘 `"Channel was abandoned"`，`v0.10.1` 接收方 <=30s 退出、落盘含 `"Channel abandoned"`、单 Cell 释放且不断连不封禁；复开通道达 `ChannelReady` | 滚动升级期间新版发出的 `TxAbort` 导致 `v0.10.1` 接收方断连、卡死或锁死 Cell | P0 |
| `ABANDON-08` | - [x] 新旧混跑②：`v0.10.1` 发起方与 `CURRENT_DEV` 单 Cell（180 CKB）接收方开外部出资通道进入 `SigningCommitment`；由新版接收方放弃并等双端清理（<=30s），`v0.10.1` 尝试提交旧交易后再复开至就绪（约 2 分钟） | 新版接收方落盘 `"Channel was abandoned"` 且单 Cell 释放；`v0.10.1` 发起方 <=30s 退出、落盘含 `"Channel abandoned"` 且旧交易提交被拒；复开通道达 `ChannelReady` | 滚动升级期间新版接收方放弃发出的 `TxAbort` 无法被 `v0.10.1` 发起方正确处理 | P1 |
| `ABANDON-09` | - [x] 新旧混跑③：`v0.10.1` 发起方与 `CURRENT_DEV` 单 Cell（180 CKB）接收方开外部出资通道进入 `SigningCommitment`；`v0.10.1` 发起方放弃并等旧版清理后，尝试再开通道 #2；再由新版接收方手动放弃并等清理后复开至就绪（约 2 分钟） | 旧版清理后新版保持连通无异常但仍滞留 `SigningCommitment`、单 Cell 仍被占用（通道 #2 失败）；新版手动放弃后立即清理并释放 Cell，复开达 `ChannelReady` | 滚动升级过渡期旧版不发通知导致新版接收方异常断连，或手动放弃无法独立恢复 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `abandon_channel` 通知对端中止与双端恢复
  - 外部出资 `SigningCommitment` 双向放弃与单 Cell 释放
    - 发起方连续放弃（含未放弃前负向对照）→ 单 Cell 接收方中止释放并复开付款：ABANDON-01 [primary] -> SPEC-01
    - 接收方放弃 → 发起方中止、旧交易提交被拒且接收方释放单 Cell 复开：ABANDON-02 [primary] -> SPEC-01
  - 多通道与 Hub 多钱包隔离
    - A 放弃不影响同对端已就绪常规通道付款，也不影响 C 对同一 Hub 的待提交通道：ABANDON-03 [primary] -> SPEC-01
  - 对端离线与重连独立恢复
    - 接收方离线期间发起方放弃不卡死；重连后接收方手动清理残留通道、发起方不断连：ABANDON-04 [primary] -> SPEC-01
  - 未接受阶段放弃的连接兼容与残留请求
    - 关闭自动接受时 `NegotiatingFunding` 放弃不断连不封禁（改造既有 `test_tmp_id`）：ABANDON-05 [primary] -> SPEC-03
- 不可放弃状态边界保护
  - 已提交签名外部 funding 交易（交易池未确认）双端调用 `abandon_channel` 均被拒并确认就绪：ABANDON-06 [primary] -> SPEC-02
- 滚动升级新旧版本混跑兼容（`CURRENT_DEV` ↔ `v0.10.1`）
  - 新版发起方放弃 → `v0.10.1` 单 Cell 接收方平滑中止、落盘并释放 Cell：ABANDON-07 [primary] -> SPEC-04
  - 新版单 Cell 接收方放弃 → `v0.10.1` 发起方平滑中止并落盘、旧交易被拒：ABANDON-08 [primary] -> SPEC-04
  - 旧版 `v0.10.1` 发起方放弃（过渡期残余）→ 新版接收方滞留锁 Cell，手动放弃独立恢复：ABANDON-09 [primary] -> SPEC-05
- 内部清理与上游单测跟进处置
  - [not_applicable] — 不符合用例偏好：`fiber-bin` 内置 Watchtower 对 `ChannelFundingAborted` 的条目清理属纯内部存储且无公开列表接口；已核查上游 `crates/fiber-bin/src/tests.rs` 新增单测 `forward_event_to_actor_removes_aborted_funding_channels_and_ignores_expired_offers` 覆盖到位（可选旁证：用 CKB 只读代理统计 `get_transactions` 周期轮询）。
  - [not_applicable] — 经用户确认删除：备份恢复 `Stale` 通道因出资交易已确认，改动前在真实黑盒节点上本就会被已确认保护拒绝（改前改后外部行为一致，仅报错文案略变），黑盒长期回归价值低。
  - [not_applicable] — 不符合用例偏好：`abandon_channel` 返回 `Ok` 后通道执行器因状态不可放弃跳过需精确控制消息先后顺序；出资已链上确认后才收到中止通知（`funding_tx_confirmed_at.is_some()`）需精确时序竞态或改写对端注入，均在用例偏好排除范围内（不维护进本仓库，必要时仅在本地跑一次性单测作补充验证）。
  - [not_applicable] — 不符合用例偏好：常规（非外部出资）通道在 `accept_channel` 后至签名发送前放弃的窗口在真实黑盒节点上仅毫秒级，无法在不停止内部链上组件或控制消息先后顺序的情况下稳定复现；上游单测 `test_abandon_channel_with_peer_accept` 已覆盖该路径。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：可中止阶段调用 `abandon_channel` 同步中止对端并释放预留资金
- Condition: 通道处于可中止的建通道阶段（如外部出资双方在 `SigningCommitment` 且未提交签名交易），未完成链上确认。
- Expected: 操作方调用 `abandon_channel` 成功、清理本地通道并落盘 `"Channel was abandoned"`，同时向对端发送 `TxAbort("Channel abandoned")`；在线对端在 `<= 30s` 内中止该通道、落盘 `FUNDING_ABORTED` 且含 `"Channel abandoned"` 并释放预留 Cell，不影响同对端其他已就绪通道或 Hub 上其他发起方的待提交通道；对端离线时操作方本地清理不卡死，对端重启重连后可手动独立清理残留通道且不引发操作方断连或封禁。
- Observable: 双方 `list_channels`（`include_closed=true` 消失、`only_pending=true` 落盘原因区分）、未放弃前负向开通道失败、放弃后旧交易 `submit_signed_funding_tx` 报错、复开 `ChannelReady` 及 1 CKB 实付双端余额守恒。
- Basis: [Fiber PR #1887](https://github.com/nervosnetwork/fiber/pull/1887)、[Fiber issue #1878](https://github.com/nervosnetwork/fiber/issues/1878)、`v0.11.0-rc3`（`6867d81a`）[`channel.rs#L1216-L1243`](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/channel.rs#L1216-L1243)、[`channel.rs#L4437-L4461`](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/channel.rs#L4437-L4461)、[`network.rs#L10415-L10439`](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L10415-L10439)。
- Source: explicit
- Testing: required

### SPEC-02：已提交签名外部出资交易后双端均拒绝 `abandon_channel`
- Condition: 发起方已调用 `submit_signed_funding_tx` 提交签名外部出资交易（停在交易池未出块确认），接收方已收到回发签名进入 `AwaitingChannelReady`。
- Expected: 发起方与接收方调用 `abandon_channel` 均返回参数错误拒绝放弃，双端通道状态不被破坏，手动出块确认后正常达到 `ChannelReady`。
- Observable: 双端 `abandon_channel` RPC 错误返回、双端 `list_channels` 状态保持及出块后的 `ChannelReady`。
- Basis: [Fiber PR #1887](https://github.com/nervosnetwork/fiber/pull/1887)、`v0.11.0-rc3`（`6867d81a`）[`network.rs#L9545-L9580`](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L9545-L9580)、[`channel.rs#L1083-L1126`](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/channel.rs#L1083-L1126)。
- Source: explicit
- Testing: required

### SPEC-03：未接受阶段放弃通道不断连不封禁
- Condition: 接收方关闭自动接受，发起方开通道停在 `NegotiatingFunding` 阶段，接收方尚未调用 `accept_channel`。
- Expected: 发起方调用 `abandon_channel` 后本地通道清理消失；对端收到未知通道的 `TxAbort` 后单次不断开连接也不封禁发起方，双方原会话保持连通、发起方不复活旧通道且可正常完成后续手动接受开通道；接收方对已放弃残留请求调用 `accept_channel` 的结果作为实测现状记录，不锁死为硬契约。
- Observable: 发起方 `list_channels` 为空且 `only_pending` 落盘 `"Channel was abandoned"`、双方 `list_peers` 会话地址不变、记录接收方残留 `accept_channel` 结果、后续新开通道达 `ChannelReady`。
- Basis: [PR #1887 评审说明](https://github.com/nervosnetwork/fiber/pull/1887#issuecomment-7833310605)、`v0.11.0-rc3` `network.rs#L2337-L2368` 及用户确认按实测现状（非契约）收口。
- Source: explicit
- Testing: required

### SPEC-04：新版放弃时 `v0.10.1` 对端平滑处理 `TxAbort` 并释放资金
- Condition: `CURRENT_DEV`（`>= v0.11.0-rc3`）与精确 `0.10.1` 建立外部出资通道进入 `SigningCommitment`（未提交），由新版节点（作为发起方或接收方）调用 `abandon_channel`。
- Expected: `v0.10.1` 对端在 `<= 30s` 内中止通道、经开通道记录落盘含 `"Channel abandoned"` 的失败原因并释放预留 Cell，不发生协议错误断连或封禁，双方可立即复开新通道并达 `ChannelReady`。
- Observable: 双端 `list_channels` 清理与 `only_pending` 落盘原因、未放弃前单 Cell 负向对照失败、旧交易提交被拒及复开 `ChannelReady`。
- Basis: [Fiber PR #1887](https://github.com/nervosnetwork/fiber/pull/1887)、`v0.10.1`（`d9b6bbd`）[`channel.rs#L1254-L1276`](https://github.com/nervosnetwork/fiber/blob/d9b6bbd/crates/fiber-lib/src/fiber/channel.rs#L1254-L1276) 与 `network.rs#L2260-L2296`。
- Source: explicit
- Testing: required

### SPEC-05：旧版 `v0.10.1` 发起方放弃时新版接收方保持稳定并可手动独立恢复
- Condition: `v0.10.1` 发起方与 `CURRENT_DEV` 单 Cell 接收方建立外部出资通道进入 `SigningCommitment`（未提交），由 `v0.10.1` 发起方调用 `abandon_channel`。
- Expected: 因旧版不发送 `TxAbort`，新版接收方保持连接无异常但仍滞留 `SigningCommitment` 且单 Cell 仍被占用（第 2 次开通道失败）；新版手动调用 `abandon_channel` 后立即清理并释放单 Cell，双方随后可复开新通道至 `ChannelReady`。
- Observable: 旧版清理后新版通道仍为 `SigningCommitment` 且第 2 次开通道失败；新版手动放弃后清理并复开 `ChannelReady`。
- Basis: 仓库 `AGENTS.md` 新旧版本混跑兼容要求、`v0.10.1` 无 `TxAbort` 发送实现及用户 G1 确认。
- Source: explicit
- Testing: required

## 验证设计

- 独立预期：
  - **单 Cell 释放与负向对照（`ABANDON-01`、`02`、`07`、`08`、`09`）**：单枚 180 CKB Cell（100 CKB 出资 + 80 CKB 找零，< 200 CKB）叠加 `external_funding_timeout_seconds >= 3600` 与 `<= 30s` 轮询上限；并在 `ABANDON-01`、`07` 放弃前显式执行“再开通道 #2 必须因容量不足失败”负向对照，独立证明 Cell 确实曾被预留且确由 `TxAbort` 立即释放。
  - **余额守恒（`ABANDON-01`、`03`）**：实付 1 CKB 前后各自读取双方通道余额，验证 -1 CKB / +1 CKB 守恒。
  - **离线与不可放弃基线（`ABANDON-04`、`06`）**：`ABANDON-04` 不以重启后复开冒充释放内存 Cell 锁，只断言残留通道可独立手动清理且不引起对端断连；`ABANDON-06` 在交易入池、接收方进入 `AwaitingChannelReady` 后验证双端拒弃并由出块就绪证明通道未受损。
- 实际入口与观察：全部通过真实 `fnn`（`release` 构型）公开 JSON-RPC 与节点启停驱动；`abandon_channel` 返回后按场景在严格 30 秒单调时钟预算内以 `list_channels({"include_closed": True})` 消失作为同步屏障（成功与异常 RPC 均裁剪剩余超时且 `try_count=1`），再做旧交易提交、复开及 `only_pending` 失败文案核对；连接不断连与防瞬断重连检查（`ABANDON-04`、`05`、`07`、`08`、`09`）在建连后（`ABANDON-04` 为重启重连后）记录双端 `list_peers` 实时会话地址（含接收端临时 TCP 源端口），配合 `connect_peer(..., save=false)`（适用处，避免本次拨号保存地址），在放弃/清理后以单次 `<= 1s`、`try_count=1` 的受限 RPC 在 2 秒有界观察窗口内至少双次采样确认会话地址完全不变（可检出含路由图触发在内的任意断连重连）。
- 复用与落点：已定向扫描 `test_cases/fiber/devnet/open_channel_with_external_funding/` 全部 8 个文件（9 个测试类）及 `test_cases/fiber/devnet/accept_channel/` 全部 12 个文件（13 个测试类），本次零新增测试文件、零新增测试类、零新增 CI 任务。① `ABANDON-01`～`04`、`06`～`09` 全部并入既有 `test_cases/fiber/devnet/open_channel_with_external_funding/test_external_funding_regressions.py::TestExternalFundingRegressions`（基类 `ExternalFundingBase`/`FiberTest`，类内单进程串行使用仓库未占用的 `31000–31999` 逐方法单调端口偏移避免 `tentacle 0.7.8` `AddrInUse`；CI 经 `.github/workflows/fiber.yml` 的 `fiber_test_open_channel_with_external_funding` 按目录收集，且 `prepare-backup.tar.gz` 打包了 `download/` 目录，Ubuntu CI 上 `v0.10.1` 二进制可执行性与 41 条整目录总耗时需在 CI 实跑核实；排除 `test_params_and_timeout.py::TestExternalFundingTimeoutLifecycle` 因强制 `1s` 超时互斥）。② `ABANDON-05` 因既有 `abandon_channel/test_abandon_channel.py` 在 `v0.11.0-rc3` 上 3/4 失败且未接入 CI，按用户已确认方案 A 并入既有已接入 CI 的 `test_cases/fiber/devnet/accept_channel/test_temporary_channel_id.py::TestTemporaryChannelId`（同属 `FiberTest` 且已配置手动接受阈值 `101 CKB`，类内单进程串行使用 `32000–32499` 逐方法单调端口偏移；CI 经 `fiber_test_accept_channel_cancel_invoice_connect_peer_disconnect_peer_backup_settle_invoice` 按目录收集）。
- 证明边界：证明真实节点黑盒 RPC/P2P/运维层面的双端清理、单 Cell 释放、Hub 多钱包隔离、离线恢复、已提交保护与 `v0.10.1` 混跑兼容；不声称黑盒证明线上未发 `TxAbort` 或内置 Watchtower 内部监控表（Watchtower 已有上游单测覆盖，已确认竞态与 `Stale` 拒弃不维护进本仓库，必要时仅在本地跑一次性单测作补充验证）。
