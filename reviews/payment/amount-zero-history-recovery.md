# 金额为 0 的路由失败按时间恢复 用例

## 导读

- **这个改动要做什么**：修复付款节点对通道级/节点级路由失败（记作金额为 0 的失败历史，如对端暂时离线导致的下一跳不可达）恢复过慢的问题：把这类失败的恢复方式从“按 1 shannon 随时间指数放大”改为“冷却 60 秒后直接按时间恢复概率”，并在后续任意一笔付款成功通过该跳后清除该失败记录，避免小额探测成功反而把更大金额卡死。
- **行为变化**：
  - 改动前（`v0.10.1`、`v0.11.0-rc2` 及更早版本）：付款经中继通过私有通道的跳点提示（`hop_hints`）向收款方支付时，若收款方短暂离线触发下一跳不可达，付款方会将该私有通道以金额 0 记入持久化的路由历史。此后按 1 shannon 衰减计算恢复时间，恢复时长随付款金额和代币小数位对数放大——0.01 CKB 约阻塞 6.9 小时、1 CKB 约阻塞 9.2 小时、18 位小数 UDT 超过 20 小时；因私有通道无全网广播更新、付款方也不拥有该通道、且重启节点会从数据库重新加载历史，收款方几秒内恢复上线后付款方仍会连续数小时报无路径。此外，若后续小额付款侥幸成功，旧逻辑会把失败门槛改写为“小额 + 1 shannon”，造成更大金额立刻被误判为流动性不足。
  - 改动后（`v0.11.0-rc3` 起）：通道级/节点级失败在 60 秒默认冷却期内保持不可路由（避免同笔支付内反复重试同一坏跳，也防止 PR 初版约 18 秒提前恢复与 60 秒失败记录更新窗口冲突）；跨过 60 秒后，无论付款金额大小或代币小数位数，该跳均可恢复探测；若探测期间遇到真实的余额不足等非零金额失败，会被正常记录为对应金额上限而不被静默丢弃；若探测成功，则彻底清除原失败时间，紧接着的更大金额付款立即放行；同时当存在等权重的健康备选通道时，寻路仍优先选择健康通道。
  - 适用范围：作用于所有使用自动寻路（含 `dry_run` 与常规付款）的付款节点，尤其影响经 `hop_hints` 使用私有末跳通道的场景；无网络协议或数据库 schema 变更，`v0.10.1` 持久化写入的旧失败记录在原目录升级至 `v0.11.0-rc3` 后可直接按新规则恢复，且新版付款方与 `v0.10.1` 中继/收款方滚动混跑兼容。
- **最怕出什么问题**：收款方短暂离线恢复后，付款方跨过 60 秒仍长时间报无路径（或重启付款方后旧记录仍按旧曲线阻塞）；冷却期内（不到 60 秒，尤其是 PR 初版约 18 秒～60 秒区间）过早恢复导致恢复后紧接着遇到的非零金额余额不足失败被静默丢弃、反复撞死同一跳；小额探测成功后没有清除原失败时间而是设下虚假金额上限，导致紧接着的大额付款失败；高小数位 UDT 大原始数值仍需等待数小时；健康备选通道反而被刚恢复的失败通道抢跑；`v0.10.1` 旧库原目录升级后丢失历史记录或无法按新规则恢复；新版付款方与未升级的 `v0.10.1` 中继/收款方混跑出现断连或恢复异常。
- **能测到什么**：在真实 `release` 构建节点（`v0.11.0-rc3` 与 `v0.10.1`）和 CKB devnet 上，通过公开 RPC（直调 `open_channel` 建公开/私有 V2 CKB 与 XUDT 通道、携带 `hop_hints` 的普通非 MPP 发票 `new_invoice` / `send_payment` / `dry_run`、通道余额与发票状态查询）以及收款方/付款方节点启停和 `v0.10.1` 原目录迁移升级，端到端覆盖 60 秒冷却窗口、跨付款方重启持久化、小额探测后立即大额放行、冷却后非零金额失败被后续寻路采用并拦截、等权重健康备选优先、18 位小数级大数值 XUDT 恢复、`v0.10.1` 旧版复现与原目录升级（含旧历史保留负对照）以及新版付款方搭配 `v0.10.1` 中继/收款方的滚动升级混跑。
- **测不到的**：① 零金额/零容量/超通道容量的纯边界入参被前置 RPC 或图容量校验拦截，且私有跳点提示在路由图中容量为无上限，30 分钟衰减常数对应的精确浮点概率（约 0.632）无公开查询接口且等待过长，已由上游 `history.rs` 单元测试覆盖；② 公开通道对端恢复后若收到有效、较新且启用的 `ChannelUpdate`，会移除对应方向上 `fail_amount == 0 && success_amount == 0` 的内存记录（公开通道重新启用后恢复付款可黑盒观察，已有 `update_channel/test_enabled.py::test_true` 覆盖启用后恢复付款，但无法在黑盒下作为纯时间衰减样本隔离）；③ 并发在途支付乱序完成（早发支付晚于新 `amount=0` 失败完成并清空 `fail_time`）缺少稳定公开排序屏障，不纳入黑盒集成测试，已按确认意见在个人 fork 分支补充 Rust 单元测试留痕（[`sunchengzhu/fiber@93a731ec`](https://github.com/sunchengzhu/fiber/commit/93a731ec47f194e176f845c3198a1d510aad702a)）；④ 永久/协议错误与瞬态错误细分类、固定惩罚权重随费率缩放及非零失败被 `amount=0` 覆盖保留冷却已由上游明确延期至 follow-up `#1890`。

依据：[Fiber PR #1889](https://github.com/nervosnetwork/fiber/pull/1889)（合并提交 `cc8660ae`，含安全审阅 Finding 1 修复 `8dea0e3d`）、[Fiber issue #1881](https://github.com/nervosnetwork/fiber/issues/1881)、[acceptance-internal#1851](https://github.com/nervosnetwork/acceptance-internal/issues/1851)，目标版本 `v0.11.0-rc3`（`6867d81a`），旧版对照与升级基线 `v0.10.1`（`d9b6bbd`），核心源码 `crates/fiber-lib/src/fiber/history.rs#L514-L564,L626-L665`、`crates/fiber-lib/src/fiber/payment.rs#L535-L549,L2207-L2216`、`crates/fiber-lib/src/fiber/graph.rs#L869-L907,L2925-L2962` 与 `crates/fiber-lib/src/fiber/network.rs#L6045-L6060`；当前 G1 与 G2 均已确认，已完成 `HIST-01`～`06` 全部 6 条用例的自动化实现与本地实跑验证（`HIST-01`～`06` 全部通过）。

## 需要你决定

- 无

## 用例

公共约定：除 `HIST-05`（`v0.10.1` 付款方原地升级至 `CURRENT_DEV`）与 `HIST-06`（`CURRENT_DEV` 付款方搭配 `v0.10.1` 中继与收款方）外，其余均使用 `CURRENT_DEV`（`release` 构型）+ `ckb 0.210.0`，不依赖 `libfaketime`（全部使用真实时钟等待编译期固定的 60 秒 `DEFAULT_MIN_FAIL_RELAX_INTERVAL`）。

- **拓扑与建连方向（规避 Linux `tentacle 0.7.8` `TIME_WAIT`）**：基础拓扑为三节点 `付款方 A --公开 V2 零费率通道--> 枢纽 H --私有 V2 零费率通道--> 收款方 S`，全程保持 H 持续在线作为唯一监听端；在 A、S 首次建连前关闭其可拨监听地址公告（devnet 配置 `FIBER_ANNOUNCE_LISTENING_ADDR=false` 并核对 H 侧不从 gossip 获知 A、S 可拨地址，仅保留 H 的监听地址供显式拨号），初次建连与每次重启后均显式由 **A → H**、**S → H** 主动出站拨号（`connect_peer(..., save=False)`），直接调用 `open_channel` RPC 开公开/私有通道（不让通用 `open_channel` 辅助方法反向由 H 拨号到 S，也不向 UDT 出资额混入 CKB 预留常量）。就绪前确认所有通道双端 `ChannelReady` 且 A 的 `graph_channels` 仅含公开通道 A-H（不含私有通道 H-S）。
- **发票与 `hop_hints` 约定**：所有发票均由收款方 S 创建普通自动结算非 MPP 发票（`payment_preimage`、`hash_algorithm="sha256"`、`allow_mpp=False`、`allow_trampoline_routing=True`，不附加 `v0.11` 专有发票属性）；付款方 A 在 `send_payment` / `dry_run` 中显式传入 H→S 的 `hop_hints` 并省略 `trampoline_hops`；每次独立实付均使用新创建发票（`dry_run=True` 仅构建路由、不派发 TLC 且不修改 `PaymentHistory`）。
- **失败触发与错误语义**：以收款方离线（`S.stop()` 且确认 H 的 `list_peers` 中 S 消失）触发 H 返回 `UnknownNextPeer` 写入 `amount=0` 失败；因中继返回 `UnknownNextPeer` 或余额不足对应的 `TemporaryChannelFailure` 后付款方会写入路由历史并立刻重试寻路，唯一末跳被历史过滤后 `get_payment.failed_error` 会被最终重试耗尽的 `no path found` 覆盖，因此不要求 `get_payment.failed_error` 保留原始中继 TLC 错误字样，而是以“离线/超额前 `dry_run` 或预热可通 → 实付终态 `Failed` 且无余额结算 → 紧接着受历史约束的负向/正向探针”构成闭环证据。
- **时间窗口与双端清账口径**：触发失败付款前记录单调时钟 `t_before`，确认付款终态 `Failed` 后记录 `t_after`；所有冷却期负向检查均须在重连恢复并核对双端原通道 `ChannelReady` 后执行，采用单次有界 RPC 且完整落在 `[t_after + 20s, t_before + 55s]` 内（跨过 PR 初版约 18 秒早放行风险点并留足 60 秒前安全余量；若前置重启或迁移耗时超出窗口，显式报准备超时而非假绿）；恢复检查统一自 `time.monotonic() >= t_after + 62s` 开始（`HIST-05` 的旧版对照自 `t0_after + 65s` 开始）。S 离线期间先核对在线端通道，S 恢复后补查 S 侧发票（失败保持 `Open`）与账本；TLC 清账统一按双端 `offered_tlc_balance == 0`、`received_tlc_balance == 0` 且 `pending_tlcs` 无活动项（仅允许已 `RemoveAckConfirmed` 的记录）判定，成功付款后同时核对四端精确余额守恒及收款端发票进入 `Paid`。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `HIST-01` | - [x] `A --公开(300 CKB)--> H --私有(200 CKB)--> S`（`A→H`、`S→H` 建连），先经 `hop_hints` 付 0.01 CKB 确认通路；停 S 后 A 付 0.01 CKB 触发 `amount=0` 失败；重启 S（`S→H`）恢复 H-S 就绪并核对 S 侧账本，在冷却期内重启付款方 A（`A→H`）恢复 A-H 就绪，在 `[t_after+20s, t_before+55s]` 内验证 `dry_run` 与新发票实付 0.01 CKB 均被拒；待 `>= t_after+62s` 后，先后对 0.01 CKB 与 5 CKB 执行 `dry_run`，再实付 0.01 CKB 探测成功后立即不等待用新发票实付 5 CKB（约 2 分钟） | 停 S 期间首笔终态 `Failed`、在线端无结算且 S 重启后该发票仍 `Open`、四端余额不变；重启 A 后在 `[t_after+20s, t_before+55s]` 内 `dry_run` 与实付 0.01 CKB 均报 `no path found`；`>= t_after+62s` 后 0.01 CKB 与 5 CKB `dry_run` 均可寻路，0.01 CKB 探测 `Success` 后紧接着的 5 CKB 无需等待直接 `Success`，双跳四端 TLC 清账、余额精确转移 5.01 CKB 且两张新发票均 `Paid` | 私有 hop-hint 短暂断连后被锁死数小时（#1881）、重启后旧历史仍阻断，或小额探测成功后误设 `amount+1` 虚假上限卡死大额付款 | P0 |
| `HIST-02` | - [x] `A --公开(300 CKB)--> H --私有(H 侧出账 10 CKB)--> S`（`A→H`、`S→H` 建连），停 S 后 A 经 `hop_hints` 付 1 CKB 触发 `amount=0` 失败；重启 S（`S→H`）恢复 H-S 就绪，在 `[t_after+20s, t_before+55s]` 内验证 `dry_run` 1 CKB 仍报 `no path found`；待 `>= t_after+62s` 后先对 20 CKB 执行 `dry_run` 确认冷却已解除，再发起单分片 20 CKB 实付触发 H-S 余额不足失败；失败清账后立即不等待分别用新发票对 20 CKB / 25 CKB 执行 `dry_run` 及实付 20 CKB，再立即用新发票实付 1 CKB（约 2 分钟） | 冷却期内（跨过 20s）`dry_run` 1 CKB 仍报 `no path found`；`>= t_after+62s` 后 20 CKB `dry_run` 恢复可寻路，随后 20 CKB 实付终态 `Failed`、发票仍 `Open`、四端余额不变且 TLC 清账；紧接其后 20 CKB 与 25 CKB 的 `dry_run` 及 20 CKB 实付立即报 `no path found`，而 1 CKB 实付立即 `Success`、发票变为 `Paid` 且双跳四端余额精确转移 1 CKB | 冷却边界早于 60s（如 PR 初版约 18s）导致恢复后的非零金额失败被 `apply_pair_result` 静默丢弃、反复重试失败跳，或错误维持全额封锁阻断小额付款 | P0 |
| `HIST-03` | - [x] `A --公开(300 CKB)--> H` 且 H-S 间有两条等权重（0 费率且相同 `tlc_expiry_delta`）平行私有通道 `HS1`/`HS2`（各 200 CKB，`A→H`、`S→H` 建连）；停 S 后 A 仅传 `[HS1]` 付 1 CKB 触发 `amount=0` 失败；重启 S（`S→H`）恢复双通道就绪；在 `[t_after+20s, t_before+55s]` 内验证仅 `[HS1]` `dry_run` 报无路径、传 `[HS1, HS2]` 实付 1 CKB 走 `HS2`；确认双通道 TLC 全部清账后待 `>= t_after+62s`，先验证仅 `[HS1]` 的 `dry_run` 已恢复可寻路，再按 `[HS1, HS2]` 顺序传等权重双提示实付 1 CKB（约 2 分钟） | 冷却期内仅 `[HS1]` `dry_run` 报 `no path found`，双提示实付 1 CKB 走 `HS2`（`HS2` 双端余额变动 1 CKB、`HS1` 不变）；`>= t_after+62s` 且双通道清账后，仅 `[HS1]` `dry_run` 恢复成功，且按 `[HS1, HS2]` 顺序传等权重双提示实付 1 CKB 仍优先走健康的 `HS2`（`HS2` 双端再变动 1 CKB、`HS1` 全程不变、发票 `Paid`） | 刚跨过 60s 冷却的低概率失败通道反超等权重健康备选通道被误选中 | P1 |
| `HIST-04` | - [x] `A --公开 XUDT(10^19)--> H --私有 XUDT(10^19)--> S`（同发行者给 A、H 铸足同一 `type_script` 的 XUDT 并备足 CKB 预留，直调 `open_channel` 设零费率并核对实际通道 UDT 余额，模拟 18 位小数大原始数值代币）；先经 `hop_hints` 付 `10^18` 原始单位 XUDT 确认通路；停 S 后付 `10^18` 触发 `amount=0` 失败；重启 S（`S→H`）恢复就绪，在 `[t_after+20s, t_before+55s]` 内验证 `dry_run` `10^18` 报 `no path found`；待 `>= t_after+62s` 后先对原失败额 `10^18` 与大额 `2 * 10^18` 依次执行 `dry_run`，再实付 `10^17` 小额 XUDT 探测成功，随后立即不等待用新发票实付 `2 * 10^18` 大额 XUDT（约 2 分钟） | 停 S 期间 `10^18` XUDT 失败且四端 XUDT 余额不变；冷却期内 `dry_run` `10^18` 报 `no path found`；`>= t_after+62s` 后在小额实付前 `10^18` 与 `2 * 10^18` `dry_run` 均直接可寻路，随后 `10^17` 小额探测 `Success`，紧接着的 `2 * 10^18` 大额 XUDT 无需等待立即 `Success`，双跳四端 TLC 清账、XUDT 余额精确转移 `2.1 * 10^18` 且两张新发票均 `Paid` | 大原始数值 UDT（如 18 位小数）仍受旧版 1-shannon 对数衰减影响需等待 20 小时以上，或小额探测后卡死大额 UDT | P1 |
| `HIST-05` | - [x] 旧版复现与原目录升级兼容（含较新记录保留负对照）：`A(精确 v0.10.1) --公开 V2(300 CKB)--> H(CURRENT_DEV)`，H-S(`CURRENT_DEV`) 间建两条平行私有 V2 通道 `HS_old`/`HS_fresh`（各 200 CKB，零费率、相同 `tlc_expiry_delta`，A、S 关闭可拨地址公告且 `A→H`、`S→H` 建连）；每次预热、造失败与探测均只传目标单通道 funding outpoint，且每轮结束后按原 `channel_id` 核对 `A-H`/`HS_old`/`HS_fresh` 六端清账与未选通道余额不变；预热两条通道各付 0.01 CKB 后，停 S 触发 `HS_old` 失败（`[t0_before, t0_after]`）并重启 S；待 `>= t0_after+65s` 在 `v0.10.1` 上对 `HS_old` 的 0.01 CKB 执行 `dry_run` 与实付；再停 S 触发 `HS_fresh` 失败（`[t1_before, t1_after]`），立即停 A 并按剩余窗口预算经 `migrate_stopped_store` 原目录迁移并启动 `A(CURRENT_DEV)`（不再重复启 A，就绪后直接 `A→H` 拨号）并重启 S（`S→H`），核对 A 的 `pubkey` 及原通道 ID/outpoint/余额不变；在统一冷却窗口 `[t1_after+20s, t1_before+55s]` 内先对 `HS_old` 执行 0.01/5 CKB `dry_run`（证共享上游可用且较旧通道恢复）再对 `HS_fresh` 执行 0.01 CKB `dry_run`（证较新旧记录被保留）；随后对 `HS_old` 连续实付 0.01 CKB 与 5 CKB；待 `>= t1_after+62s` 后验证 `HS_fresh` 恢复 `dry_run` 与 0.01 CKB 实付（约 3 分钟） | `>= t0_after+65s` 时旧版 `v0.10.1` 对 `HS_old` 的 `dry_run` 与实付 0.01 CKB 仍报 `no path found`（复现 `#1881`）；原目录升级至 `CURRENT_DEV` 后节点身份及三通道原 ID/outpoint/余额保持一致；在 `[t1_after+20s, t1_before+55s]` 内，已超 65s 的 `HS_old` `dry_run` 0.01/5 CKB 立即通过，而较新的 `HS_fresh` `dry_run` 0.01 CKB 仍报 `no path found`（证迁移保留而非清空旧历史）；随后 `HS_old` 连续实付 0.01 CKB 与 5 CKB `Success`（`HS_fresh` 余额不变）；`>= t1_after+62s` 后 `HS_fresh` 恢复 `dry_run` 并实付 0.01 CKB `Success`，三通道六端 TLC 清账、余额守恒且成功发票均 `Paid` | 旧版 `v0.10.1` 持久化写入的 `amount=0` 路由失败记录升级到新版后整体丢失、迁移损坏，或原通道升级后仍无法按新规则恢复付款 | P0 |
| `HIST-06` | - [x] 反向滚动升级混跑：`A(CURRENT_DEV) --公开 V2(300 CKB)--> H(精确 v0.10.1) --私有 V2(200 CKB)--> S(精确 v0.10.1)`（零费率、`A→H`、`S→H` 建连，普通非 MPP 发票且不含 `v0.11` 专有属性）；先经 `hop_hints` 付 0.01 CKB 确认跨版通路；停 S 后 A 付 0.01 CKB 触发 `amount=0` 失败；重启 S（`S→H`）恢复 H-S 就绪并核对 S 侧账本；在 `[t_after+20s, t_before+55s]` 内验证 A 的 `dry_run` 0.01 CKB 仍报 `no path found` 且各对端连接不异常断开；待 `>= t_after+62s` 后对 0.01 CKB 与 5 CKB 执行 `dry_run`，再实付 0.01 CKB 探测成功后立即不等待用新发票实付 5 CKB（约 2 分钟） | 预热 0.01 CKB `Success`；停 S 期间首笔终态 `Failed` 且在线端无结算、S 重启后该发票仍 `Open`；冷却期内 `dry_run` 0.01 CKB 报 `no path found` 且 `A-H`、`S-H` 连接保持活跃；`>= t_after+62s` 后 0.01 CKB 与 5 CKB `dry_run` 均可寻路，0.01 CKB 与 5 CKB 连续实付 `Success`，`A(CURRENT_DEV)`、`H(v0.10.1)` 与 `S(v0.10.1)` 四端 TLC 清账、余额精确转移 5.01 CKB 且两张新发票均 `Paid` | 滚动升级过渡期中，已升级付款方经未升级 `v0.10.1` 中继/收款方路由时出现协议误判、断连或 `amount=0` 失败无法按 60s 规则恢复 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 金额为 0 的路由失败（`UnknownNextPeer`）冷却与按时间恢复
  - 单条私有 hop-hint 通道冷却、跨付款方重启持久化与金额无关恢复
    - 60 秒冷却期内（`[t_after+20s, t_before+55s]`，含重启付款方后）阻塞，`>= t_after+62s` 后 0.01/5 CKB 恢复，小额探测成功后立即大额放行：HIST-01 [primary] -> SPEC-01, SPEC-02
    - 18 位小数级大原始数值 XUDT（`10^18`、`2 * 10^18`）在 60 秒后先经 `dry_run` 证金额无关恢复，再小额探测并立即大额放行：HIST-04 [primary] -> SPEC-01, SPEC-02
  - 冷却结束后的非零金额失败更新与降级
    - 60 秒后先证 20 CKB `dry_run` 恢复，再实付命中 H-S 10 CKB 余额不足并被后续寻路采用，立即拦截 >=20 CKB 且放行 1 CKB（且不误限额健康上游 A→H）：HIST-02 [primary] -> SPEC-01, SPEC-03
  - 恢复通道与健康备选通道的路由优先级
    - `>= t_after+62s` 且清账后，等权重（0 费率、相同 `tlc_expiry_delta`）平行私有通道按 `[HS1, HS2]` 顺序传参仍优先走健康的 `HS2`：HIST-03 [primary] -> SPEC-01
  - 新旧版本兼容与原目录升级持久化
    - `v0.10.1` 付款方在 `>= t0_after+65s` 仍锁死；原地迁移至 `CURRENT_DEV` 后，较新的 `HS_fresh` 仍在冷却期受阻（证历史保留），已超 65s 的 `HS_old` 立即恢复放行大小额，随后 `HS_fresh` 满 62s 也恢复：HIST-05 [primary] -> SPEC-01, SPEC-02, SPEC-04
    - 反向滚动升级混跑：`CURRENT_DEV` 付款方经 `v0.10.1` 中继与收款方在 60 秒冷却与恢复、小额探测后大额放行全流程正常且双端账平：HIST-06 [primary] -> SPEC-01, SPEC-02, SPEC-05
- 内部边界、已有契约与其他非集成项
  - [not_applicable] — 不符合用例偏好（纯内部数学与入参边界）：`eval_probability` 中 `amount == 0`、`capacity == 0` 与 `amount > capacity` 被公开 RPC 入参或图容量过滤前置拦截（且私有 hop hint 容量为 `u128::MAX`）；30 分钟衰减常数对应的精确浮点概率值（约 0.632）无公开查询接口且等待过长；上游 `crates/fiber-lib/src/fiber/tests/history.rs::test_history_amount_zero_failure_recovers_over_time` 已完整断言。
  - [not_applicable] — 排除为纯时间衰减样本（既有公开图广播契约）：公开通道对端恢复后若发出有效、较新且启用的 `ChannelUpdate`，`history.rs#L823-L839` 仅移除对应方向上 `fail_amount == 0 && success_amount == 0` 的内存记录；公开通道重新启用后恢复付款可黑盒观察（已有 `test_cases/fiber/devnet/update_channel/test_enabled.py::test_true` 覆盖启用后恢复付款，但尚未覆盖已有 `amount=0` 失败记录被清除），因该路径无法把历史时间衰减与图广播清除剥离，本批通过私有 hop-hint 通道隔离测试 PR #1889 的时间恢复规则。
  - [not_applicable] — 不符合用例偏好（需精确消息到达排序）：早发在途支付晚于新 `amount=0` 失败完成并清空 `fail_time` 缺少稳定公开同步屏障，不纳入黑盒集成回归；已按确认意见基于 `v0.11.0-rc3` 在个人 fork 分支补充两条 Rust 单元测试留痕（[`sunchengzhu/fiber@93a731ec`](https://github.com/sunchengzhu/fiber/commit/93a731ec47f194e176f845c3198a1d510aad702a)，[CI #52545099224](https://github.com/sunchengzhu/fiber/actions/runs/52545099224) RocksDB 与 SQLite 双套件全绿通过，供验收评论引用）。
  - [not_applicable] — 非本 PR 范围：永久/协议失败与瞬态失败细分类、惩罚权重随金额/费率缩放及非零失败被 `amount=0` 覆盖保留冷却（安全审阅 Finding 2）已由上游明确延期至后续 issue `#1890`。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：`amount=0` 失败在 60 秒冷却期内不可路由，跨过 60 秒后按时间恢复且仍低于健康通道优先级
- Condition: 路由历史中某通道方向存在 `fail_time != 0 && fail_amount == 0` 记录（例如经私有 `hop_hints` 路由时中继因下跳离线返回 `UnknownNextPeer`），且目标金额 `0 < amount <= capacity`。
- Expected: 在 `elapsed_since(fail_time) < min_fail_relax_interval`（默认 60 秒）期间（含跨过 PR 初版约 18 秒早放行风险点及重启付款方重新加载持久化历史后），该跳评估概率为 `0.0`，自动寻路（含 `dry_run`）跳过该跳并在无备选时返回 `no path found`；当 `elapsed_since(fail_time) >= 60s` 后，概率直接按 `1 - exp(-elapsed / 30min)` 恢复并跨过 `DEFAULT_MIN_PROBABILITY`（`0.01`），与金额大小及代币小数位无关（CKB 与 `10^18` / `2 * 10^18` 级 XUDT 在任何实付清零前即可通过 `dry_run` 寻路）；但因恢复初期概率仍远低于健康通道，在存在等权重（同 0 费率、同 `tlc_expiry_delta`、无在途 TLC）健康备选通道时自动寻路仍优先选择健康通道。
- Observable: `send_payment(dry_run=True)` 与 `send_payment` 的 `no path found` 拒绝或 `Success` 终态、双跳四端通道余额变动、TLC 清账状态及收款端发票状态。
- Basis: [Fiber PR #1889](https://github.com/nervosnetwork/fiber/pull/1889)、[Fiber issue #1881](https://github.com/nervosnetwork/fiber/issues/1881)、`v0.11.0-rc3`（`6867d81a`）`crates/fiber-lib/src/fiber/history.rs#L626-L665`、`crates/fiber-lib/src/fiber/graph.rs#L2925-L2962` 与 `crates/fiber-lib/src/fiber/network.rs#L6045-L6060`。
- Source: explicit
- Testing: required

### SPEC-02：`amount=0` 失败后的首次成功彻底清除失败时间，不对更大金额设虚假上限
- Condition: 某通道方向在 `PaymentHistory` 中处于 `fail_time != 0 && fail_amount == 0` 状态，跨过 60 秒冷却后一笔较小金额付款成功通过该通道。
- Expected: `apply_pair_result` 将 `fail_time` 置 `0` 而非把 `fail_amount` 改写为 `small_amount + 1`；紧接着不等待任何额外冷却，远大于探测额的后续付款（CKB 与大数值 XUDT）可立即通过同一跳寻路并成功结算。
- Observable: 小额探测 `Success` 后立即使用新发票发起大额 `send_payment` 均成功，双跳四端 TLC 清账、通道余额精确转移且收款端两张新发票均变为 `Paid`。
- Basis: [Fiber PR #1889](https://github.com/nervosnetwork/fiber/pull/1889)、`v0.11.0-rc3`（`6867d81a`）`crates/fiber-lib/src/fiber/history.rs#L524-L535`。
- Source: explicit
- Testing: required

### SPEC-03：60 秒冷却后恢复探测遇到的非零金额失败正常记录并降级为金额上限
- Condition: 通道因 `amount=0` 失败冷却满 60 秒后恢复探测（`dry_run` 已可寻路），随后的单分片大额付款在该跳遇到余额不足返回非零金额失败（中继因 `TlcAmountExceedLimit` 映射为 `TemporaryChannelFailure`）。
- Expected: 因 `elapsed >= min_fail_relax_interval`，`apply_pair_result` 不再提前丢弃该非零失败，而是将其记为 `fail_amount = refused_amount`（末跳收款侧金额）并刷新 `fail_time`；紧接着对新发票的该拒绝金额及更大金额的 `dry_run` 与付款立即报 `no path found`，同时远小于真实余额的小额付款可立即经同一通道成功。
- Observable: `>= 62s` 后先证 20 CKB `dry_run` 成功；随后 20 CKB 实付终态 `Failed`、发票仍 `Open`、四端余额不变且 TLC 清账；紧接着新发票的 20/25 CKB `dry_run` 与 20 CKB 实付立即报 `no path found`，而 1 CKB 实付立即 `Success`、发票 `Paid` 且四端余额精确守恒。
- Basis: [Fiber PR #1889 安全审阅与修复提交 `8dea0e3d`](https://github.com/nervosnetwork/fiber/pull/1889#issuecomment-7834754943)、`v0.11.0-rc3`（`6867d81a`）`crates/fiber-lib/src/fiber/history.rs#L536-L549,L639-L654`、`crates/fiber-lib/src/fiber/payment.rs#L2207-L2216`。
- Source: explicit
- Testing: required

### SPEC-04：`v0.10.1` 持久化写入的 `amount=0` 失败记录在原目录升级至 `CURRENT_DEV` 后较新记录保持生效、较旧通道立即恢复付款
- Condition: `v0.10.1` 付款方经两条私有 V2 通道单通道 `hop_hints` 分别在不同时刻写入一条已超 65 秒的旧 `amount=0` 失败记录（`HS_old`）与一条仍在冷却期的新 `amount=0` 失败记录（`HS_fresh`），且超过 65 秒时 `v0.10.1` 对 `HS_old` 仍报 `no path found`；随后停机保留原数据目录经标准预检与迁移流程升级至 `CURRENT_DEV`（`>= v0.11.0-rc3`）。
- Expected: 原目录迁移成功，节点身份（`pubkey`）与原 V2 通道（`channel_id`、`channel_outpoint`、余额）保持一致，迁移未清空历史库——在统一冷却窗口 `[t1_after+20s, t1_before+55s]` 内，已超 65 秒的 `HS_old` 立即恢复可路由（证明共享上游可用且原通道升级后立即恢复付款），而较新的 `HS_fresh` 仍被冷却拦截报 `no path found`（证明较新旧记录被保留）；随后 `HS_old` 连续放行 0.01 CKB 与 5 CKB，待 `HS_fresh` 跨过 62 秒后同样恢复并成功结算。（说明：此设计检出历史整体丢失与较新记录丢失，对已超 65 秒的 `HS_old` 单条记录本身不做“保留并恢复 vs 仅该条被删”的额外区分。）
- Observable: 升级前 `v0.10.1` 在 `>= t0_after+65s` 时 `HS_old` 的 `dry_run` 与实付报 `no path found`；升级后 `node_info.version >= v0.11.0-rc3`、节点身份与三通道原 ID/outpoint/余额不变；在 `[t1_after+20s, t1_before+55s]` 内仅放必要 `dry_run`（先 `HS_old` 0.01/5 CKB 通过，再 `HS_fresh` 0.01 CKB 报 `no path found`）；随后 `HS_old` 连续两笔实付 `Success`；`>= t1_after+62s` 后 `HS_fresh` 恢复 `dry_run` 与 0.01 CKB 实付 `Success`，每轮三通道六端清账且未选通道余额不变。
- Basis: 仓库 `AGENTS.md` 升级路径与旧数据兼容偏好、[Fiber PR #1889](https://github.com/nervosnetwork/fiber/pull/1889)（`TimedResult` 存储前缀与编码无变更）、`v0.10.1` 与 `v0.11.0-rc3` `store_impl/mod.rs` 及 `framework/helper/channel_upgrade.py::migrate_stopped_store`。
- Source: explicit
- Testing: required

### SPEC-05：滚动升级过渡期新版付款方与 `v0.10.1` 中继及收款方混跑兼容
- Condition: 付款方 A 已升级至 `CURRENT_DEV`（`>= v0.11.0-rc3`），中继 H 与收款方 S 仍运行 `v0.10.1`，三方通过公开/私有 V2 通道及普通非 MPP 发票（`allow_trampoline_routing=True`、无 `v0.11` 专有属性）经 `hop_hints` 付款并遭遇 `S(v0.10.1)` 短暂离线。
- Expected: `H(v0.10.1)` 返回的 `UnknownNextPeer` 能被 `A(CURRENT_DEV)` 正常记录为 `amount=0` 失败而不引发节点断连或协议错误；冷却期内 `A` 拒绝路由且各对端连接保持活跃；跨过 60 秒后 `A` 对大小额恢复寻路、小额探测后立即放行大额，双端跨版本账本完全守恒。
- Observable: 跨版预热付款 `Success`；离线期间失败且无结算；冷却期内 `dry_run` 报 `no path found` 且 `list_peers` 连接不断；`>= t_after+62s` 后 0.01/5 CKB `dry_run` 成功且连续两笔实付 `Success`，`A(CURRENT_DEV)`、`H(v0.10.1)`、`S(v0.10.1)` 四端 TLC 清账、余额精确转移且发票 `Paid`。
- Basis: 仓库 `AGENTS.md` 新旧版本节点兼容性要求、[Fiber PR #1889](https://github.com/nervosnetwork/fiber/pull/1889)（无 P2P/RPC 协议变更）及 `v0.10.1`/`v0.11.0-rc3` V2 通道与普通发票协议兼容性核对。
- Source: explicit
- Testing: required

## 验证设计

- 独立预期：
  - **时间窗口与反假绿（`HIST-01`～`06`）**：使用真实时钟并记录失败前后的单调时间窗 `[t_before, t_after]`，所有用例（含 `HIST-05` 的 `HS_fresh`）统一在 `[t_after + 20s, t_before + 55s]` 内用单次有界 RPC 做必须失败的 `no path found` 负向对照（排除 PR 初版约 18 秒早放行或通道意外未入历史；`HIST-05` 将预检、迁移启动与重连受剩余时间预算约束且窗口内只放必要的 `HS_old`/`HS_fresh` `dry_run`，若准备超时直接报准备超时而非假绿，Linux CI 实测预算若无法稳定满足则收窄该案声明），在 `>= t_after + 62s` 做恢复正向断言；`HIST-04` 在任何小额实付清零前先对 `10^18` 与 `2 * 10^18` 做 `dry_run` 独立证明高小数位大数值按时间恢复；`HIST-05` 以 `HS_old`（`>= 65s` 旧版失败对照 + 升级后立即恢复）搭配 `HS_fresh`（升级后冷却期负对照 + 满 62s 恢复）证明迁移保留较新记录且较旧通道立即恢复付款。
  - **余额守恒与双端发票/TLC 闭环（`HIST-01`～`06`）**：全部使用零费率双跳 V2 通道（CKB 与 XUDT）及带 `allow_trampoline_routing=True`、`allow_mpp=False` 的普通自动结算新发票，离线期间先查在线端通道、S 恢复后补查 S 侧发票（`Open`）与账本；TLC 清账统一要求双端 `offered_tlc_balance == 0`、`received_tlc_balance == 0` 且无非 `RemoveAckConfirmed` 活动持单；成功支付后核对四端精确余额转移与发票 `Paid`；`HIST-03` 在双通道零费率、相同 `tlc_expiry_delta`、已清账且按 `[HS1, HS2]` 顺序传参下独立验证 `HS2` 变动而 `HS1` 全程严格为 `0`。
  - **Finding 1 数学对照（`HIST-02`）**：`>= 62s` 后先证 20 CKB `dry_run` 可寻路（证 `amount=0` 冷却已解除），再在同一 55 秒预算内实付 20 CKB 终态 `Failed` 且无结算，紧接着同时要求“新发票 20/25 CKB 立即 `no path found`（证非零失败未丢弃）+ 无 `hop_hints` 的 `A→H` 20 CKB 单次 `dry_run` 仍可寻路（排除失败误记到健康上游 `A→H`）+ 新发票 1 CKB 立即 `Success`（证 `amount=0` 已被降级而非全阻断）”，联合排除假绿。
- 实际入口与观察：全部经真实 `release` `fnn` 公开 JSON-RPC（`connect_peer`、`open_channel`、`list_channels`、`graph_channels`、`new_invoice`、`get_invoice`、`send_payment`、`get_payment`、`list_peers`、`node_info`）及节点启停/`migrate_stopped_store` 原目录迁移驱动，关闭 A、S 的可拨监听地址公告（`FIBER_ANNOUNCE_LISTENING_ADDR=false`）并采用 `A→H`、`S→H` 出站建连规避 Linux `tentacle 0.7.8` `TIME_WAIT`，不依赖 debug-only 字段或 `libfaketime`。
- 证明边界：黑盒层证明真实节点在公开 RPC 下的 60 秒冷却、跨重启持久化（由 `HIST-01`/`HIST-05` 验证）、大小额 CKB / 大数值 XUDT 按时间恢复、小额成功后清除失败时间、冷却后非零金额失败被后续寻路采用、等权重健康备选优先、`v0.10.1` 原目录升级保留与恢复以及 `CURRENT_DEV → v0.10.1` 反向混跑；其中 `HIST-03` 在 `release` 构型下 `get_payment` 不暴露中间 `routers`，集成层先以单通道 `HS1` `dry_run` 与单跳正对照确认 `HS1` 在线可路由后再以六端精确余额变化证明最终结算走 `HS2` 且 `HS1` 为零变动，而首次尝试路由 `outpoint` 的精确断言由上游 Rust 单测 `test_graph_private_hop_hint_recovers_after_amount_zero_failure` 覆盖；同样不宣称直接读取内部 `PaymentHistory` map 或 30 分钟精确浮点概率值（由上游 Rust 单测覆盖）。
- 复用与落点：已定向扫描 `test_cases/fiber/devnet/send_payment/path/` 全部 7 个活跃文件（7 个测试类）及 `test_cases/fiber/devnet/send_payment/params/`（含 `test_hophint.py::TestHopHint`），均由 CI 任务 `.github/workflows/fiber.yml:273-307`（`fiber_test_send_payment_params_path`，串行执行 `params`、`path` 与 `send_payment_with_router`，已解压含 `download/fiber/0.10.1/fnn` 的 `prepare-backup.tar.gz`）按目录收集。拟零新增测试文件、零新增测试类、零新增 CI 任务，将 `HIST-01`～`06` 并入既有同职责路由历史回归类 `test_cases/fiber/devnet/send_payment/path/test_final_hop_route_history.py::TestFinalHopHistory`（基类 `FiberTest`，原已承载 `history.rs` 的 `#1752`/`#1884` 回归且逐方法隔离历史与故障；因原 `8700+` 端口段扩至 12 个方法后会跨入同目录 `test_pending_tlc_protocol_slices.py` 的 `8800+` 且 `8720+` 与 `send_payment_with_router/test_router_custom_records.py` 重合，自动化时将 `TestFinalHopHistory` 端口基准迁移至全仓库未占用的 `30100–30999` 并在 G2 与批量阶段正反序验证 `FHP-01`～`06` 与新增用例；6 条新增用例预计增加约 13 分钟，G2 与批量实跑将记录实测耗时并评估 CI 单作业总时长）。排除 `test_hophint.py::TestHopHint`（属 `params/` 参数校验职责且无端口偏移）、`test_private_channel.py`（基础联通性无历史逻辑）与 `test_pending_tlc_*.py`（专用 125 持单压测夹具）。
