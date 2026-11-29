# 重连超时与资金回收：CURRENT_DEV 主回归（源自 #1711）

## 导读

要测的是保管通道资金的 **A**：对端丢库后，当前版本能否自动关闭原通道并拿回钱；对端正常恢复时，会不会误关。只让当前版本充当旁边正常付款的 C，证明不了 A 的行为。上轮 334.91 秒自动强关的是 v0.10.1；在两个当前节点上实跑过的是正常恢复持单，并非丢库强关。

## 本轮范围

`PR1711-01`～`07` 的自动化按确认的 V2 方案替换 Legacy 变体，不默认双跑。涉及升级的用例仅用旧版建通道；注入故障时 A、B 均运行 `CURRENT_DEV`。`06` 本次调整评审：使用正式 CLI 恢复已经落后的备份，B 保留最新账本；不再把裸目录启动当作正式恢复，也不把此用例的结果当作裸目录问题已修复。`08` 保持原 Legacy 场景及 skip。

## 用例

### 版本与共同前提

- **升级组：** A、B 用正式 v0.10.1 在空目录相互建立 **V2** 原通道并双向付款。记录两端身份、通道 ID、funding outpoint、两端余额和各自最新承诺；正常停机备份，用 `FiberConfigPath.CURRENT_DEV` 打开两份原目录，重连后逐端比对记录并双向付款。升级后才注入故障；A、B 此后的每次启动、CLI 恢复及另外的健康节点 C 均用 `CURRENT_DEV`。旧版仅造数据，不替新版作超时决定。`04` 的当前版对照和本次 `06` 从头就用两个 CURRENT_DEV 节点；同版停启不算升级。
- **Legacy 边界：** v0.9.1 创建的是 Legacy 通道，活动通道不由 V2-only 新版恢复；不重试旧二进制、不用空目录或新开的通道冒充升级成功。保持同一身份清空库仅用于表内明确指定的故障对端 B。`08` 的历史前提和累计期限保持不变。
- **空库对端的自动强关组（不含 06）：** B 丢库前正常停机备份，只移走通道库，保留密钥；以双方新查 `list_peers`、B 无原通道、A 仍有原 ID 确认无响应窗口。用单调钟累计在线时间：正式期限 300 秒，前 290 秒检查没有提前关闭，390 秒含检查裕量；预定离线和启动耗时不算在线，意外断连不得沿用旧起点。普通停启或重连各限 120 秒。
- **资金：** 从原 funding 找到花费交易，核对事前记录的 A 承诺、V2 承诺输出与结算见证，再跟到可用收款 cell。按故障前账本算应归 A 的本金、预留容量及应收 TLC；CKB 只扣 A 实际承担的费用，UDT 数量精确相等且 CKB 另算。以原 funding、V2 输出和见证判断，不沿用 Legacy 的 57 字节布局或 99 CKB 预留。广播后资金回收另限 660 秒；允许 devnet 正常出块，不缩短重连的墙钟期限。A–C 双向探针每 30 秒单独记账。
- **持单和备份：** 只用公开发票/RPC 和正常停机操作。`04/05` 等双方可见同一笔入站 TLC、发票 Received、稳定 60 秒，并核对到期余量覆盖用例。`05` 以双方 `list_channels` 的关闭标志核对均已收发 Shutdown（组合语义为 AWAITING_PENDING_TLCS），尚未在等承诺上链，同一笔持单仍未结、funding 未花，再让 B 丢库；直到自动广播后才给原像。仅见 ShuttingDown 不足以排除还在等对端答复。`07` 使用当前节点生成的完整备份和当前 CLI；先在 B 离线时公开查到 Stale，再让空库 B 重连。表中耗时是每变体的估算，不是实测结果。

复选框只表示该 ID 有代码映射。`01`～`07` 的十个执行变体均以 CURRENT_DEV 为被测节点：按各自场景使用原 V2 通道或当前版新建通道；`06` 的测试目标是正式恢复，非版本迁移。`08` 仍按原 Legacy 路径跳过。映射本身不表示实跑通过。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `PR1711-01` | - [x] 已升级到 CURRENT_DEV 的 V2 A–B 无在途款，B 丢库后同身份重连并保持在线；A–C 双向付款（CKB、UDT 各 12–18 分钟，上限 22 分钟） | 前 290 秒不提前关，390 秒内 A 自动广播消费原 funding 的承诺；广播后 660 秒内 A 的本金按资产到账，A–C 仍可双向付款且账本正确 | 新版故障通道卡住资金，或拖累健康通道 | P0 |
| `PR1711-02` | - [x] 升级后的空闲 V2，A 持续运行；同身份空库 B 在线 150 秒、离线 390 秒，再重连（15–21 分钟，上限 26 分钟） | 离线时原 funding 未花；两次累计在线前 290 秒不提前关、390 秒内自动广播强关，不从第二次连接重新给 300 秒；广播后 660 秒内 A 收回本金 | 新版重连清零导致资金迟迟不退，或把离线算进期限 | P1 |
| `PR1711-03` | - [x] 升级后的 V2，空库 B 重连 150 秒后正常重启 A；A 用 CURRENT_DEV 打开原目录再连 B（14–20 分钟，上限 24 分钟） | 原 ID、funding 和账本保留；双方确认重连后重新计时：前 290 秒不花费，390 秒内 A 自动广播；广播后 660 秒内 A 收回本金一次 | 新版重启丢失恢复检查或丢账 | P1 |
| `PR1711-04` | - [x] 旧 V2 升级、CURRENT_DEV 新建 V2 两组各留一笔 B→A 持单；B 离线 390 秒后从原目录恢复，结算并再观察 390 秒（各 15–19 分钟，上限 23 分钟） | 原 funding 始终未花；原发票 Paid、付款 Success；双方锁定额归零、原 hash 无非终态 TLC，余额只变一次，再双向付款成功 | 成功恢复仍被误关，或持单漏付、重付 | P0 |
| `PR1711-05` | - [x] 升级后的 V2 有 B→A 持单；合作关闭仍待结算时 B 丢库重连，A 自动强关后才提交原像（CKB、UDT 各 12–18 分钟，上限 22 分钟） | 同一次连接无进展 390 秒内 A 自动广播；广播后 660 秒内链上实收本金及该笔应收款各一次，发票 Paid，无遗留本方应收资金 | 新版在合作关闭中卡死，或状态已关但收不到持单资金 | P0 |
| `PR1711-06` | - [x] 两个 CURRENT_DEV 节点建 V2；A 留存正式备份后原通道再完成至少三笔付款。A 用 `--restore` 恢复旧备份，连持最新账本的 B，在线观察 390 秒（约 10–15 分钟，上限 19 分钟） | 重连前原通道为 Stale，A 的承诺哈希等于备份时且不同于最新值；A 不广播该旧承诺。若 funding 未花，A 保持 Stale，换回最新原目录后按最新余额双向付款；若发生关闭，只接受已核实由 B 发出的最新承诺 | 漏掉恢复隔离而发布已撤销承诺，或误把 B 的合法关闭算成 A 误发 | P0 |
| `PR1711-07` | - [x] CURRENT_DEV 从升级后生成的正式备份用 CLI 恢复 A，确认 Stale；同身份空库 B 重连，观察 390 秒（9–13 分钟，上限 17 分钟） | A 仍为 Stale、RPC 可用，原 funding 未花且没有广播旧承诺 | 新版把未经核对的备份当作最新账本而误关 | P0 |
| `PR1711-08` | - [x] v0.9.1 创建的 Legacy CKB 通道升级后有一笔 B→A 持单；B 保留身份丢库重连，A 提交原像，B 按 150＋150＋90 秒在线窗口经历两次停机断连和空库重连，A 持续运行；自动强关后核款（16–24 分钟，上限 28 分钟） | 累计在线无进展期限为 300 秒，离线暂停、重连不清零；加检查裕量后 390 秒内自动广播强关，随后 660 秒内 A 本金和应收款扣实际费用后到账，超时仍悬挂判失败 | 对端反复重置恢复计时，使已请求结算的入站资金长期卡住 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- CURRENT_DEV 接管可迁移的旧 V2 后：
  - 无在途款，持续无响应，另有健康通道：PR1711-01 [primary] -> SPEC-01, SPEC-04
  - 离线暂停、重连累计；A 不重启：PR1711-02 [primary] -> SPEC-01, SPEC-02, SPEC-04
  - 等待中 A 正常重启：PR1711-03 [primary] -> SPEC-01, SPEC-04
  - B 保留完整数据，持单正常恢复；与两个当前节点新建的 V2 对照：PR1711-04 [primary] -> SPEC-02, SPEC-04
  - 合作关闭还在等持单，B 随后丢库：PR1711-05 [primary] -> SPEC-01, SPEC-04
  - 正式恢复为 Stale，B 无原通道：PR1711-07 [primary] -> SPEC-03
- 两个 CURRENT_DEV 新建 V2，CLI 正式恢复已落后的 A，B 保留最新账本：PR1711-06 [primary] -> SPEC-03
- 历史 Legacy，反复短连接且已请求结算（保留 skip）：PR1711-08 [primary] -> SPEC-05
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：有可用最新承诺的 V2 在持续重连无进展时有界退出
- Condition: 已可付款的原 V2 处于就绪或合作关闭等待持单状态；连接已恢复但 B 无此通道。没有其他临期 TLC，不人工强关。
- Expected: 持续在线无进展超过 300 秒时走自动关闭；观察裕量至 390 秒。已广播的承诺不能再算作此次超时。
- Observable: 原 funding 的消费、故障前 A 最新承诺的对应交易、后续真实链上兑付；不从日志推断是哪一个内部定时器触发。
- Basis: [V2 重连计时修复](https://github.com/nervosnetwork/fiber/commit/554f7c64bf4065398e45be6d0df9b41efa2a147d)、[V2-only 的就绪与合作关闭规则](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L6567-L6591)。
- Source: explicit
- Testing: required

### SPEC-02：V2 离线暂停，在线无进展时间累计，成功恢复后不误关
- Condition: A 持续运行，B 未取得恢复进展就断线重连，或 B 用完好的原库正常恢复。
- Expected: 前者累计两次在线时长，不计离线；后者能继续付款，完整观察窗口内不误关。A 进程重启会开始新的完整窗口：以双方新查 `list_peers` 确认重连为起点，前 290 秒原 funding 仍 live 且池中无其消费，390 秒内应自动广播。
- Observable: 两端所见连接、原 funding 是否消费、发票与付款终态、按方向记录的余额。
- Basis: [V2 在线累计计时与本端重启规则](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L5773-L5776)、[V2 恢复评审](pr1733-v2-recovery-claim-protection.md)；其 `PR1733-01` 是新建 V2 的累计重连，本表 `02` 核对迁移的原 V2，不复制其三段连接和健康通道组合。
- Source: explicit
- Testing: required

### SPEC-03：正式恢复的 A 保持隔离，不以对端的账本代替本地新鲜性证明
- Condition: A 用 CURRENT_DEV 的 `--restore` 恢复可付款 V2 通道的完整备份。06 中备份已落后、B 持最新账本；07 中 B 保留身份但没有原通道。
- Expected: A 在重连前已将原通道隔离为 Stale；重连或超过 300 秒不授权它发布旧承诺。06 的 B 可以用自己最新的承诺关闭；07 的 B 没有原通道，两者的链上预期不同。
- Observable: 正常启动后通过 RPC 核对 A 身份、原通道 ID、funding outpoint 和 Stale。06 用恢复前留存的承诺标识辨认原 funding 的池中及链上花费，并区分 A 与 B 的本地广播。
- Basis: [V2 正式备份隔离及恢复核验](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L10900-L10908)、[V2 握手先验证恢复历史](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L12104-L12129)。[CLI 恢复时持久化 Stale](https://github.com/nervosnetwork/fiber/blob/7a61b748d8cc5e55959e41f38a72f1f84916beff/crates/fiber-lib/src/store/restore.rs#L31-L49)。这不覆盖直接以旧目录启动，也不承诺从隔离状态自动回到 Ready。
- Source: inference
- Testing: required

### SPEC-04：运维后资金可兑现且其他通道继续工作
- Condition: 真实出资通道经历升级、数据丢失、正常重启或强关，原像由测试控制，另有健康对端。
- Expected: 原本金及应得 TLC 按独立账本到账，无重复付款/消费；健康通道继续支付。本端正常重启后按新的在线窗口自动关闭，不重复消费原 funding。
- Observable: CKB/UDT 收款输出、实际费用、发票和付款终态、健康通道新付款与余额。
- Basis: PR 解决 TLC 长期停滞的目标，结合真实资金通道的验收需求推导；源码触发强关本身不证明到账。
- Source: inference
- Testing: required

### SPEC-05：已请求结算的入站付款应有不被重连反复推迟的退出期限
- Condition: Legacy 通道的本端持有有效最新承诺，仅有已承诺入站 TLC，已提交正确原像；同身份对端丢失通道数据，反复在单次 300 秒超时前断开并重连，始终没有恢复进展。
- Expected: 累计在线无进展期限为 300 秒，离线暂停但不清零、重连继续累计；在累计在线 390 秒内广播自动强关，广播后另给 660 秒墙钟验证本金及应收款到账。正常恢复完成、单纯离线以及本端旧数据待核对不据此直接强关。
- Observable: 实际连接时间线、同一 funding 的消费、目标 TLC 与发票的新查询结果、本端最终可用 CKB 收款输出及独立余额账本。
- Basis: 用户指出“SPEC-02 不就会导致资金一直卡住”并要求补例，随后确认累计在线规则并选择“300 秒（建议）”，附加 90 秒检查裕量。风险来源：[重连计时清零](https://github.com/nervosnetwork/fiber/blob/ab6364f1169bde596a7342f08767e79a4750a8ca/crates/fiber-lib/src/fiber/channel.rs#L6857-L6904)、[旧协议 ACK 判定与恢复标记](https://github.com/nervosnetwork/fiber/blob/ab6364f1169bde596a7342f08767e79a4750a8ca/crates/fiber-lib/src/fiber/channel.rs#L6393-L6440)、[恢复期间延后 TLC 操作](https://github.com/nervosnetwork/fiber/blob/ab6364f1169bde596a7342f08767e79a4750a8ca/crates/fiber-lib/src/fiber/channel.rs#L2950-L2968)。这是用户确认的验收要求，不是已证明当前实现满足的行为。
- Source: explicit
- Testing: required

## 验证设计

- **06 的判断依据：** 固定保存 A 生成的完整备份及其对应的旧承诺；三笔付款均成功且两端无未结 TLC 后，从两端 RPC 分别记录最新承诺及余额，确认 A 的承诺已变化，并保留 A 最新原目录。承诺标识均须非空。B 暂时离线；A 用 CLI 恢复后，重连前查同一身份、通道 ID、funding 及 Stale，并要求 `A 恢复后哈希 == A 备份时哈希 != A 三笔后哈希`。B 以未替换的最新原库上线，核对其哈希仍等于三笔后记录的 B 最新值。07 仍测空库 B，不改其用例。
- **06 的观察窗口：** 从双方可见重连起观察满 390 秒。双方须持续在线，A 的 RPC 及两端本次启动后的广播日志须可读；按节点和原通道 ID 辨认本地发布，任何 A 对该通道的关闭广播尝试即失败。并行查询交易池及链上原 funding 的花费；即使 B 抢先入池也不能掩盖 A 同时发布。若有花费，必须将 B 本地广播的实际 txid 对上消费交易，再按 Fiber RPC 口径去除补入的 cell deps，核实交易是事先保存的 B 最新承诺。出现未知来源或丢失观察不算通过。
- **06 的收尾：** funding 全程未花时持续确认 Stale，再换回 A 留存的最新原目录，验证原通道双向付款及最新账本。若 B 保护性关闭，只接受经核对的 B 最新承诺，继续观察至窗口结束，不对已关闭通道发起付款；该分支证明的是旧承诺未发布，并未验证钱包兑付金额。若去掉 CLI 恢复的 Stale 标记，或允许超时从隔离状态发布旧承诺，本用例应失败。此前裸目录用例的运行结果不作为这条 CLI 用例的结果。

- 升级成功须在原通道上按两个方向发起新付款；支付哈希、两端余额与 funding 分别核对，不能把两个进程启动算作迁移成功。正式验收时记录解析到的构建，不在用例内固定当前提交号。
- 正例用原 funding 的实际消费和新鲜钱包结果确认；若 B 空库不再有付款记录，不以此否定 A 的真实到账。负例同时检查原 funding 仍是 live、交易池中没有花费原 funding 的交易；06 另按恢复前独立记录的承诺标识核对花费方；对端合法关闭时不适用 funding 始终 live 的断言。
- 上轮混合环境的丢库结果不计入 CURRENT_DEV 主路径；此前 CURRENT_DEV 新建 V2 的正常恢复结果只覆盖 `04` 的一个变体。后者不替代升级样本，也不替代丢库后的自动强关。
- 原 #1711 验证的是 v0.9.1 创建的 Legacy；其断线清零、Legacy 资金布局以及历史结果保留作对照。当前方案不声称复现那个精确 PR 构建，也不重复测试新版按设计拒绝活动 Legacy 库。

依据：[PR #1711](https://github.com/nervosnetwork/fiber/pull/1711)，已于北京时间 2026-11-06 合并。PR 报告 base `20a0ba487dcebebb9770a91819bdef51fdc246ce`、head `3c8ff0536ad5d720dcc50776504f2002ae558b50`；本地保存的是 squash 提交 `ab6364f1169bde596a7342f08767e79a4750a8ca`，其实际父提交为 `3bdb69f60c3eb58e156b66069eaca2bddf115f01`。已逐文件核对 GitHub 三个 patch 的全部 hunks 与本地父提交→squash diff 一致；不把 base→squash 之间其他资金交易改动算进本 PR。

## 原 PR 的覆盖与改动影响（以下为历史记录）

三个变更文件分别是 `channel.rs` 的期限/条件/连接时钟，`network.rs` 的测试消息保持种类，以及 `tests/channel.rs` 的四条上游回归。后两处测试设施没有新增公开 RPC。上游覆盖：丢恢复消息会强关、纯离线不强关、拒绝恢复消息后停止计时、状态和时间边界。测试使用 20 秒期限和内部状态/消息钩子，主强关用例只检查关闭状态，未断言真实到账，也没有在途 TLC；因此本批新增的实际升级、资金与运维组合有独立价值。

PR 作者报告两条旧版失败/新版通过及 25 条恢复测试通过；本轮未复跑，只记为作者结果。V2 验证后重放和 funding watchdog 在代码中保留独立分支；本批不据此宣称那些分支已由 Python 覆盖。

- `H32V2-05` → `test_cases/fiber/devnet/compatibility/test_full_hash_old_data.py` 仅一处映射：真实 Legacy 升级、恢复原通道并付款/结算，可复用升级路径，不覆盖丢数据后的 5 分钟等待。
- `PR1728-01` → `test_legacy_settlement_balances.py` 的 CKB、UDT 两个方法：可参考精确链上到账、费用和整体超时；都是正常结算后主动强关，不替代本批自动强关。
- `PR1677-01/02/04/08` → `test_channel_v2_recovery_chaos.py` 四个方法：已有 RPC 重连、正常重启、路由/混合故障及 TLC 收敛断言；预期继续适用，但都是新建 V2，故障窗口短，既不覆盖旧通道也不覆盖 390 秒无响应。本批不改写原评审。
- `test_channel_actor_disconnect_reconnect.py::test_pending_hold_tlc_settles_after_disconnect_reconnect` 与 `send_payment/offline/test_pr1466_reestablish_retry.py` 可借用持单和双向观察，只有正常快速重连，未做长离线/升级/实际链上回收。
- `backup/test_dlp_backup_restore.py` 整个类标记 skip，引用的 `backup_now` 在目标版本也未注册，且旧用例没有长于 5 分钟的无响应观察；不是有效执行覆盖。直接目录回滚与 CLI 恢复进入待核对状态有不同前提，分别保留 `06/07`。
- 八条用例均映射到 `test_cases/fiber/devnet/connect_peer/test_reestablish_timeout.py`；其中 `08` 按用户要求 skip。`08` 补上原评审误排除的反复短连接场景；初版独立复核结论不作为这一新增风险已被覆盖的证据。

## 原 PR 的验证设计

- **独立账本**：故障前读取双方余额，测试端记录每笔成功付款和持单金额。无持单强关时 A 应得故障前余额；`05` 的 B→A 金额 m 成功兑现后 A 应得 A0+m，B 的权益 B0−m；`04` 的同一笔只记一次。CKB 另计预留容量和实际交易输入减输出的费用，UDT 数量精确核对、CKB 费用分开，不以宽松余额容差吞掉付款。
- **资金观察**：检查原 funding outpoint 的消费链，核对承诺和结算输出的收款脚本、资产数量及归属。A 的钱实际成为可用 cell，且没有属于 A 的残留承诺/TLC 资金才算回收；B 空库没有原付款记录，`01/05` 不要求其凭空恢复 `get_payment`。也不以 A 回款推出 B 的空库已恢复。
- **实际入口**：公开 `open_channel/new_invoice/send_payment/get_payment/get_invoice/settle_invoice/list_channels/list_peers/connect_peer/shutdown_channel`、正常 FNN 启停/自动备份/迁移/恢复 CLI，以及 CKB 公开查询和 devnet 出块。每次使用新的 RPC/链查询；日志仅诊断。
- **负例有效性**：`06` 的停机副本来自真实可付款旧通道，之后至少三次已完成的付款使其明显落后；两份副本均不改数据库字段。先成功探针、再回滚观察、最后恢复最新副本成功探针。`07` 先通过 CLI 的真实恢复并在 B 离线时由 RPC 看到 Stale，再让同身份空库 B 连接。禁止用本端未启动或对端未连接的观察冒充保护成功。
- **反复重连的独立判据**：`08` 的起点为 A 保留最新承诺时的余额 A0 与唯一入站付款 m；只提交一次正确原像，预期应收为 A0+m，费用及预留容量另按实际链上输入输出核算。`settle_invoice` 返回成功或发票状态变化均不单独代表到账。逐轮查询 pending TLC、funding 是否 live、承诺是否广播及 A 钱包变化；连通性抖动期间自动关闭后，实际兑付才证明资金退出。故障停止后的长连接触发关闭或人工强关只能用于清理，不计入通过结果。
- **其他期限的边界**：旧协议恢复期间 ACK 超时判定受 `reestablishing` 限制；收到的 TLC 到期主要安排移除，而恢复期间本地移除被延后。发出的 TLC 在 ChannelReady 下另有到期强关路径，因此 `08` 特意不放本端发出的 TLC，并让入站 TLC 的实际到期时间超出全程预算，避免把别的超时误计为恢复期限得到修复。这些是固定源码分析，尚未实测。
- **重现边界**：`01/02/05` 应可在修复前后用相同旧通道副本形成“旧版长期不关/新版有界关”的外部对照，但本轮未运行。`03/04/06/07` 是运维及误关保护回归，不强求 base 必失败。直接观察的有限等待不能证明永远不误关；`06` 的外部现象也不声称逐条解码了握手。
- **未纳入**：强杀持久化承诺、长离线且 TLC 到期退款、长期混合版本运行；V2 精确重放/funding 行为留给现有上游测试。有限轮数反复断连已纳入 `08`，无须无限运行或精确控制协议消息顺序。

## 初版设计核验（七条用例时）

测试项目 HEAD `004e5132bbc00e0b1c0c150fd1a6c06b96395a87`；保留工作区既有改动。本地 `fiber/` 为有修改的 `p2p-tap-full-payment-hash`，HEAD `4319344528ded25e9c024a66f6783736387d21a9`；读取上述固定 Git 对象，没有切换或更新 checkout，也没有使用其定制行为。

`download/fiber/current/fnn --version` 实际输出 `fnn Fiber v0.10.0-rc1 (7aa1d5d 2026-11-09)`；`download/fiber/0.9.1/fnn --version` 输出 `fnn Fiber v0.9.1 (9a561b3 2026-09-10)`。默认链快照为 `source/fiber/data.2026.0929.tar.gz`；合约目录 README 标注 `701d8c8a08790dd61c64f695aaa5fbed22e4b8ad`，与运行链实际部署的对应关系本轮未验证。自动化前须固定构建、通过真实迁移和探针、记录链上 commitment-lock code/data hash；不得用最新 current 的结果替代固定 PR 版本。

结构检查命令：`python3 /Users/guopenglin/.codex/skills/ai-test-agent-skill/scripts/check_test_design.py --root /Users/guopenglin/PycharmProjects/gp5/fiber-py-integration-test --review reviews/pr1711-reestablish-timeout.md` → `cases: 7`，退出 0；SPEC-04 提示预期需人工确认，已在前文列明。这只检查文档结构，不证明运行行为。

编辑前后均运行 `python3 scripts/check_test_map.py`，退出 1：既有孤儿 `PMP-01, PMP-02, PMP-03, PMP-04, PMP-05, PR1677-09, SETTLE-01`，无重复评审 ID；用例数由 78 增至 85，已映射仍为 72。本批 0/7 映射，符合设计阶段；未跨范围修改原有问题。

独立 B 复核：只读子代理 `/root/pr1711_design_review`，`fork_turns=none`，读取原始 PR 元数据/三文件 diff、固定源码和本评审，无继承主代理对话；不声称主机级隔离认证。结论无阻断项；两项 P2 已处理：上游单测仅称代表性条件反例，`05` 增加合作关闭等待与 funding live 的外部前提。B 核对了旧通道创建版本、空库对端、直接回滚/CLI 恢复差异和 300+60 秒期限；节点、资金和总耗时均未实测。

可审阅的 [文档补丁](/private/tmp/pr1711-test-analysis/changes.patch)、[验证回执](/private/tmp/pr1711-test-analysis/reports/document-checks/execution.json)、[原始验证输出](/private/tmp/pr1711-test-analysis/reports/document-checks/execution.log)、[回滚脚本](/private/tmp/pr1711-test-analysis/rollback.py) 随本批保留。验证在隔离副本执行文档添加、结构检查和回滚；回滚只删除内容仍与本批一致的新文档，不触及既有文件。这不是节点测试结果。原始材料为同目录的 `pr.json`、`product.diff`。

## 反复重连补例核验

本轮仅新增 `PR1711-08`、补充 SPEC-05，并修正 SPEC-02 的证明边界；原 01～07 七行逐字保留。用户纠正已追加到 `reviews/review-feedback.md`，未修改自动化或 TEST-MAP。

独立 B 增量复核沿用只读会话 `/root/pr1711_design_review`，重新检查固定源码与新增设计。指出的 P1“总期限是否含离线、到期时如何判广播”和 P2“提前退出与至少三轮冲突”均已修订，并经有界复核确认解决。复核时累计在线 T、离线暂停但不清零仍为候选规则；随后用户已确认规则并选择 T=300 秒，当前用例据此校准观察窗口。该复核没有执行节点，也没有把有限观察当作永久锁死的证明。

结构检查同上命令输出 `cases: 8`，退出 0，列出 `PR1711-08` 的待确认预期及 SPEC-04/05 的推论。`python3 scripts/check_test_map.py` 退出 1，仍为原有七个孤儿映射，无重复评审 ID；当前本评审 0/8 映射。全仓其他任务的映射变动不归入本次新增用例。

本轮补丁、隔离副本验证与回滚位于 [/private/tmp/pr1711-test-analysis/reconnect-case](/private/tmp/pr1711-test-analysis/reconnect-case)：[changes.patch](/private/tmp/pr1711-test-analysis/reconnect-case/changes.patch)、[execution.json](/private/tmp/pr1711-test-analysis/reconnect-case/reports/document-checks/execution.json)、[rollback.py](/private/tmp/pr1711-test-analysis/reconnect-case/rollback.py)。此回滚恢复补例前的两份文档，保留之前已有的七条用例与反馈；它与初版“删除新文档”的回滚用途不同。


## PR1711-08 自动化与实测

用户确认后仅实现 `PR1711-08`，原 `01`～`07` 七行保持原文且未自动化。本评审映射为 **1/8**；复选框表示存在映射，本次节点结果为失败。

当前代码：[test_reestablish_timeout.py](../test_cases/fiber/devnet/connect_peer/test_reestablish_timeout.py)。以下是重命名前的历史执行记录：当时测试默认升级至 `current`，使用 `PR1711_FNN_BIN=.build/pr1711/fnn` 指向独立构建的固定 squash 提交 `ab6364f1169bde596a7342f08767e79a4750a8ca`。未修改产品源码、恢复期限或 P2P 消息，使用独立端口 27114/27115/27127～27130 和测试目录 `tmp-pr1711`。

构建命令（在 `.build/pr1711-source`）：`cargo build --release --locked --offline --bin fnn --target-dir ../pr1705-target`，输出 `Finished release profile [optimized] target(s) in 1m 54s`，退出 0。固定二进制输出 `fnn Fiber v0.10.0-rc1 (ab6364f 2026-11-06)`，SHA-256 为 `a4a0a1f45e973635606dbb8cd0777b289a2bf0f074cdfed160bc7b082a916a29`；源工作树无变更。旧节点输出 `fnn Fiber v0.9.1 (9a561b3 2026-09-10)`，SHA-256 为 `8db5416d9a23b6df6799f4d716c78400913358510315ca2d468466df17899984`。实际链上 commitment-lock code cell 为 `0x157446f77b9468f63ae741dc66e6e987b470eb2e5f66fdde62d7c90f96042202:0`，数据 hash 为 `0x91c057ff3bf85e43ccd4baad81b9d675d1e982b85d4343e1741ac08b99e85c93`。

聚焦执行入口：

```bash
PR1711_FNN_BIN=.build/pr1711/fnn venv/bin/python -m pytest   test_cases/fiber/devnet/connect_peer/test_pr1711_reestablish_timeout.py::TestReestablishTimeout::test_inbound_settlement_exits_despite_repeated_reconnects   -q -s -o log_cli_level=WARNING
```

本次通过 skill 的 `run_with_evidence.py` 包装执行，并生成原生 JUnit；完整实际 argv、输入哈希、源提交、原始输出和退出状态见 [execution.json](../reports/pr1711-08-exact/execution.json) 与 [execution.log](../reports/pr1711-08-exact/execution.log)。最初沙箱端口绑定报 `PermissionError`；获准启动本地节点后完成正式执行，以下结果来自该次实际执行。

- **前置条件成立**：官方 v0.9.1 建通道并双向付款；双方正常停机升级，原 channel_id、funding、余额及最新承诺 hash 保持一致，升级后双向探针成功。B→A 唯一持单稳定 60 秒，实际 TLC 到期时间扣除正式构建提前移除裕量后仍覆盖 28 分钟；A 没有出站在途 TLC。B 停机移走 store 后保留原身份，三轮均由双方 `list_peers` 确认连接，B 的通道列表为空。A 第一次重连后只提交一次原像，RPC 返回 `{}`。
- **实测失败**：三个确认在线窗口分别为 **150.0207、149.9889、90.0131 秒**，两次停机间各保持至少 10 秒已观察到的离线；累计 **390.0228 秒**。最后查询中原 funding 仍 `live`，没有交易池或已确认交易消费它，通道仍 `ChannelReady`、唯一入站 TLC 仍 `Committed`、发票仍 `Received`，A 钱包净增 **0**。A 故障前通道本金为 **402 CKB**，另有 **2.00000017 CKB** 应收款；均未通过本次自动退出回收。
- **原始判定**：`AssertionError: PR1711-08: 累计在线 390.02s 后仍未自动广播强关`；pytest 输出 `1 failed in 533.74s (0:08:53)`，退出 **1**；JUnit 为 1 failed、0 errors、0 skipped。回执 `inputs_unchanged: true`。失败保留为普通断言，没有标记 skip/xfail，也没有用后续长连接、恢复 B 旧库或人工强关改判。
- **证明边界**：已证明固定 PR 版本未满足用户确认的累计在线期限。尚未进入自动广播之后的 660 秒资金核对分支，该分支本次没有运行验证；有限观察也不证明资金永久不可取回。测试结束正常停止并清理本次节点目录，连接时序与完整节点日志保存在 [运行证据目录](../reports/pr1711-08-kbno5o2i/)。

收集检查输出 `1 test collected in 0.20s`，退出 0，仅证明发现规则有效。结构检查输出 `cases: 8`，退出 0；SPEC-04 的既有确认提示对应尚未进入自动化的其他用例。项目级 `python3 scripts/check_test_map.py` 输出 `review cases: 86`、`automated cases: 75`，退出 1，仍为原有七个孤儿映射 `PMP-01`～`PMP-05`、`PR1677-09`、`SETTLE-01`，无重复评审 ID；本次仅新增 `PR1711-08` 映射。该分类已在 Makefile 和既有 connect_peer CI 目录范围内。

本轮的 [补丁](/private/tmp/pr1711-test-analysis/automation/changes.patch)、[补丁及回滚验证回执](/private/tmp/pr1711-test-analysis/automation/reports/artifact-checks/execution.json)、[回滚脚本](/private/tmp/pr1711-test-analysis/automation/rollback.py) 保留了修改前评审及当前测试副本。回滚只在两份文件仍与本次输出一致时恢复评审并删除新测试；不碰其他工作区改动。


## 旧版自动化范围（历史）

用户要求“08用例先skip 补充其他用例”，并确认“只用 v0.9.1，04 加 V2 对照”。现有七条行为的预期保留，旧版变体按该决定收窄；`08` 复用公共准备、观察及资金核对方法并标记 skip，保留累计等待要求和历史失败结论。

`PR1711-01/05` 各有 CKB 和 UDT 两个方法，`04` 有 Legacy 与新建 V2 两个方法，`02/03/06/07` 各一个方法，合计十个执行变体；加上 skip 的 `08`，原生 pytest 收集为十一条。八个 ID 均有映射，skip 不计为行为验证通过。

公共辅助仅复用通道准备、持单、启停、连接观察和资金核对。回归代码不管理 evidence 文件或 signal；运行记录由外部命令保存。自动强关仍使用正式 300 秒期限；等待上链领取时通过公开 devnet `generate_epochs` 生成真实区块以满足相对锁定期，不修改系统时钟或节点超时。`05` 的 Paid 与 TLC 终态检查保留在资金回收的 660 秒总期限内。

### 旧版实测与验证

本批分组运行，统一使用 `PR1711_FNN_BIN=.build/pr1711/fnn` 固定到 `ab6364f1169bde596a7342f08767e79a4750a8ca`，沿用上文记录的正式二进制和 v0.9.1 身份。各组使用独立端口和目录；完整 argv、输入哈希、原始输出、原生 JUnit 和退出码保存在对应回执中。初跑与修正后的回执分别保留。

最终结果：`PR1711-01`～`PR1711-07` 的 **10 个变体均已分批通过**，`PR1711-08` 按要求 skip。历史重跑的失败和重复 skip 不累加为最终结果。所有回执均为 `inputs_unchanged: true`；早期通过的测试源码副本保存在 [first-pass-test.py](/private/tmp/pr1711-test-analysis/remaining-cases/first-pass-test.py)，后续复核覆盖了准备清理、钱包查询和 CLI 恢复调整。

| 执行组 | 原生结果 | 退出码 | 说明与回执 |
| --- | --- | --- | --- |
| `01` CKB | `1 passed in 425.74s` | 0 | 自动强关、实际本金及健康通道均通过；[回执](../reports/pr1711-01-ckb/execution.json) |
| 资金组初跑 | `2 failed, 1 passed` | 1 | `05` CKB 通过；两条 UDT 已核对链上领取交易，但钱包净增检查超时；[回执](../reports/pr1711-funds/execution.json) |
| `04` Legacy / V2 | `2 passed` | 0 | 离线、原目录恢复、持单结算和后续完整观察均通过；[回执](../reports/pr1711-healthy/execution.json) |
| 备份组初跑 | `1 failed, 1 passed, 1 skipped` | 1 | `06` 通过；`07` CLI 覆盖既有只读密钥失败；`08` skip；[回执](../reports/pr1711-backups/execution.json) |
| 重启组初跑及首次重跑 | 各 `2 errors` | 各 1 | 初跑为准备阶段共享临时文件冲突；首次重跑被残留测试进程占用端口阻止，均未执行行为断言；[初跑](../reports/pr1711-restarts/execution.json)、[首次重跑](../reports/pr1711-restarts-retry/execution.json) |
| `01/05` UDT 复核 | `2 passed in 938.04s` | 0 | 本金、持单款、CKB 费用及钱包实际净增均正确，`05` 发票和 TLC 终态也通过；[回执](../reports/pr1711-udt-final/execution.json) |
| `07` 恢复及 `08` skip 复核 | `1 passed, 1 skipped in 456.49s` | 0 | 正式 CLI 恢复身份及 Stale 状态，空库对端重连后完整观察通过；[回执](../reports/pr1711-restore-final/execution.json) |
| `02/03` 重启组复核 | `2 passed in 1527.24s` | 0 | 本端重启及对端离线后重新计时均自动关闭并回收本金；[回执](../reports/pr1711-restarts-final/execution.json) |

已修正测试准备和观察方式：各组启动错开，避免框架共用 `/tmp/tmp.data`、`/tmp/demo.json`；准备失败时停止并清理本用例节点；UDT 钱包查询使用 A 的实际锁参数；`07` 正常停机后保留现有只读身份密钥，让 CLI 向空目标路径恢复备份。最后一项避免覆盖既有只读文件，本例验证的是恢复后的待核对保护；直接覆盖只读密钥的 CLI 行为不在本批修复。产品源码、正式超时及用例预期均保持不变。

已完成的正向证据包括：`01` CKB 在 333.79 秒、UDT 在 331.08 秒自动强关；`05` CKB 在 352.98 秒、UDT 在 351.61 秒自动强关，持单和本金分别领取并按实际费用核对；`03` 本端重启后 361.49 秒自动强关并到账。`04` 的两个版本与 `06/07` 均完成各自的完整负向观察。`02` 先观察在线 150 秒和离线 390 秒均不关闭，第二次连接后 349.33 秒自动强关，本金扣 784 Shannon 结算费后到账。

收集检查：`venv/bin/python -m pytest test_cases/fiber/devnet/connect_peer/test_pr1711_reestablish_timeout.py --collect-only -q` → `11 tests collected in 0.18s`，退出 0。结构检查命令同上 → `cases: 8`，退出 0，仍保留 SPEC-04 的推论提示。最终 `python3 scripts/check_test_map.py` → `review cases: 94`、`automated cases: 82`，退出 1；孤儿仍为原先 `PMP-01`～`PMP-05`、`PR1677-09`、`SETTLE-01`，无重复 ID。本批为 **8/8 映射、10 个执行变体通过、08 skip**；全仓新增的其他评审不计入本批范围。所有本批测试目录及监听端口均已清理。

本批交付：[修改后文件副本](/private/tmp/pr1711-test-analysis/remaining-cases/modified)、[补丁](/private/tmp/pr1711-test-analysis/remaining-cases/changes.patch)、[补丁与回滚验证回执](/private/tmp/pr1711-test-analysis/remaining-cases/reports/artifact-checks/execution.json)、[回滚脚本](/private/tmp/pr1711-test-analysis/remaining-cases/rollback.py)。隔离副本验证从原 1/8 映射应用补丁到 8/8、11 个测试方法且仅 08 skip，并恢复三份文件；反馈的回滚基线保留其他任务同期追加的内容。回滚须显式传入 `--root`，且仅在三份文件仍与本批输出一致时执行。

## 此前的长期回归入口（历史）

测试改名为 `test_reestablish_timeout.py` 时，升级目标是当时仍支持 Legacy 的 `CURRENT_DEV`。切到 V2-only 后，曾由 v0.10.1 接管活动 Legacy 库；这条路径不是 CURRENT_DEV 主测。当时的入口沿用 `FiberTest` 的默认端口。现在仍用同一框架和 `tmp-reestablish-timeout` 目录，本组在独立回环端口运行，避免长时间观察中接入其他 devnet；不需要 PR 专用二进制或环境变量。

按后续反馈，密钥保留、正式 CLI 恢复和节点停启集中到 `FiberTest.restore_fiber_from_backup`，用例只调用该方法并核对 Stale 状态、身份及重连后的保护行为。删除版本包装、`--version` 查询、版本打印和旧提交号断言；测试文件不再导入 `os` 或 `subprocess`。

当前运行入口：`venv/bin/python -m pytest test_cases/fiber/devnet/connect_peer/test_reestablish_timeout.py -q -s`。上文固定提交、旧文件名、环境变量和端口均为历史实测记录，不作为当前运行配置；原有 10 个通过结果属于该次固定构建执行。

本次维护验证：新入口收集到 11 条，单独执行已跳过的反复重连用例输出 `1 skipped`，均退出 0。封装后使用仓库 `current`（`7aa1d5de724fb28b8ddfc663f5da792ff48f1ee9`）执行 `venv/bin/python -u -m pytest test_cases/fiber/devnet/connect_peer/test_reestablish_timeout.py::TestReestablishTimeout::test_cli_restored_stale_channel_waits_without_force_close -q -s -o log_cli_level=WARNING`（运行时另传原生 JUnit 路径），输出 `1 passed in 458.68s`，退出 0；完整命令、二进制哈希和结果见 [聚焦回执](../reports/reestablish-restore-current/execution.json)。8 条评审与 11 处映射保持一致；结构检查退出 0，全仓映射检查仍报原有七个孤儿。维护的 [补丁](/private/tmp/reestablish-regression-cleanup-20261110/changes.patch)、[补丁及回滚验证回执](/private/tmp/reestablish-regression-cleanup-20261110/reports/artifact-checks/execution.json)、[回滚脚本](/private/tmp/reestablish-regression-cleanup-20261110/rollback.py) 单独保存。
