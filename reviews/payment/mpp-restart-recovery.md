# MPP 付款重启后失败分片恢复用例

## 导读

- **这个改动要做什么**：修复多路径付款（MPP）在某个分片已经失败且未完成替换分片下发前发生节点重启后，付款一直卡住、即便之后出现新的可用通道也不再继续补发的问题。
- **行为变化**：改动前，重启后已失败且无在途通道工作的 MPP 分片不会再触发重新路由，节点即使重连其他可用通道或新建通道，付款也会一直停在未完成状态；改动后，节点会在启动时登记这类待恢复的 MPP 付款，在后续有自有通道重新上线或新建就绪时自动补发替换分片（并对短时间内的多次通道上线做约 10 秒防抖合并，且在暂无可达路由时保留待恢复状态而不直接判失败）。当前该改动位于 `nervosnetwork/fiber` PR #1900（尚未合入 `develop` 或 `v0.11.0-rc2`），仅作用于包含该提交的新版真实节点。
- **最怕出什么问题**：该补发时漏补发导致付款永久卡死（例如部分分片仍在途时漏算剩余金额，或重启瞬间失败分片仍有待清理通道回执而漏登记）；不该补发时乱补发导致资金风险或无效骚扰（例如已超过调用方超时时间或发票已过期仍继续发出替换分片甚至完成扣款、因永久性错误失败的分片重启后仍被反复重试、替换分片已在途时再次收到其他通道上线导致重复扣款）；以及无关通道或高费率绕路先上线时把原本可恢复的付款提前永久判为失败。
- **能测到什么**：在本地 devnet 上使用未修改的真实 `release` 构型节点和公开 JSON-RPC，无需篡改数据库或植入钩子，即可通过「一分片在途 hold 持单 ＋ 另一分片经 4 条无出向余额的中继通道连续失败耗尽单次尝试上限」稳定构造真实的多片失败前置状态；据此覆盖重启后经备选通道重连恢复、防抖合并与无关通道先上线、重启后新开通道唤醒、替换分片在途时二次通道上线不超付、多笔并发恢复隔离，以及超时/过期、永久失败、入账扩容与高费率绕路边界。
- **测不到的**：精确卡在「付款写盘完成、通道尚未清理移除回执」崩溃窗口的重启漏登记、单笔同时含「已失败分片 ＋ 重试中分片」混合态下的并发重连冲突、20 毫秒内存定时器未触发即强杀的窗口，以及内部寻路次数的精确计数无法仅靠黑盒接口稳定复现或直接观测；其中前两项已通过 Rust 实证复现出真实缺陷，按项目「集成无法覆盖项的跟进」规则纳入上游反馈清单，不勉强写成脆弱的黑盒用例。

依据：`nervosnetwork/fiber` PR #1900（head `3fe8595eb6de3f3d5cf8e1f29dd9f568e1a60794`，base `1705ddcb`，Fixes #1856，对应 `acceptance-internal#1864`）；`crates/fiber-lib/src/fiber/network.rs`、`crates/fiber-lib/src/fiber/payment.rs`、`crates/fiber-lib/src/fiber/channel.rs`、`crates/fiber-lib/src/fiber/graph.rs`、`crates/fiber-types/src/payment.rs` 源码审计、本机 Rust 实证测试及 `release` 构型真实节点验证。**注：本文件及 `MPPR-01`～`MPPR-05` 自动化映射尚未执行独立 B 评审；`MPPR-06`～`MPPR-10` 全部保留为 `待确认`（未自动化），须经人工确认与上游缺陷处置后再跟进。**

## 需要你决定

- `MPPR-06`（关联 `SPEC-04`）：重启后若已超过调用方 `timeout` 或发票已过 `expiry`，产品预期应为在本地直接终止/拒绝补发，还是允许继续尝试？PR #1900 当前实证在超过 `timeout` 后仍会补发分片并**完成扣款成功**，发票过期后仍会向网络发出新分片（Codex 评审意见在 commit 2 中未处理）。需决定是否先推动上游 PR #1900 修复后再按“不补发/本地失败”断言。
- `MPPR-07`（关联 `SPEC-05`）：多片 MPP 中一片在途、另一片因永久性业务错误（如 `InvoiceCancelled` / `IncorrectOrUnknownPaymentDetails`）失败后重启，是否应禁止恢复该永久失败分片？PR #1900 当前实证会将其误判为可恢复并在通道上线时继续补发。需决定是否先推动上游修复。
- `MPPR-08`（关联 `SPEC-06`）：已上线通道通过入账结算增加本地出向余额后，是否需要唤醒待恢复的 MPP 付款？PR #1900 当前实证仅监听通道上线/重连，不监听入账余额更新，因此付款仍停留在等待态直至其他通道重连或新开通道。需决定这是预期限制（按不唤醒断言并记录文档）还是需上游补充唤醒。
- `MPPR-09`（关联 `SPEC-07`）：带 `max_fee_amount` 限制的 MPP 在重启后若高费率低容量绕路先于零费率直连通道上线，是否应推迟恢复而非提前永久失败？PR #1900 当前实证因路径容量探测误用总费率上限且推迟白名单未包含该错误，会直接把整笔付款永久置为 `Failed`。需决定是否先推动上游修复。
- `MPPR-10`（关联 `SPEC-08`，真机实测新发现 P0 缺陷）：真 2 分片 MPP（1 片满额在途于通道 `D`，1 片失败于 `B`）重启后，若承载满额在途分片的健康通道 `D` **先于**备选通道 `E` 或新建通道重连上线，是否应保持待恢复并等待后续可用通道补发？在 PR #1900（`3fe8595`）真实 `release` 节点实测中，`channel.rs:8316` 的 `get_local_channel_update_info()` 将 `outbound_liquidity` 设为 `to_local_amount` 而未扣减 `offered_tlc_balance`，导致 `D` 上线触发 `RecoverFailedMpp` 时误把剩余分片路由到已满额的 `D`、立即触发 `TlcAmountExceedLimit -> TemporaryChannelFailure`，随即落入 `20ms` 常规 `RetrySendPayment(defer_unavailable_route=false)` 并在找不到其他路径时将 `session.status` 永久置为 `Failed`（外部 `get_payment` 因仍有在途分片而被 `effective_status()` 掩盖为 `Inflight`），后续 `E` 重连或新建通道再也无法恢复。需先推动上游 PR #1900 修复后再自动化验证。
- **CI 基线门禁（影响全部 `MPPR-01`～`MPPR-10`）**：PR #1900 尚未合入 `nervosnetwork/fiber` 的 `v0.11.0-rc2`（当前 CI 固定版本）或 `develop`。本批用例在 `v0.11.0-rc2` 上会复现旧缺陷（重启后卡住不恢复）；当前 `MPPR-01`～`MPPR-05` 以 Draft PR 形式提交，待上游 `#1900` 修复合入且升级 CI 固定 `fnn` 基线后再转正式并合并。

## 用例

公共约定：
- **环境与版本**：独立 `FiberTest`（每个场景独立数据目录，避免节点重启与拓扑状态污染）；仅使用 `release` 构型真实 `fnn` 二进制，无需任何额外环境变量或私有 RPC。
- **可稳定复现的多片前置构造（纯公开接口，无时序竞争）**：以 `A`（发起方）、`B`（无出向余额中继）、`D`（健康在途持单中继）、`E`（备选恢复中继）、`C`（收款方）组成 devnet 拓扑。建链：`A --(600 CKB)--> D --(2000 CKB)--> C`（左端出资），`A --(600 CKB)--> B`（A 出资），`B <==(4 条 2000 CKB 公开通道，均由 C 单边出资、B 侧出向余额 0)== C`；收款方 `C` 创建 `1000 CKB`、`allow_mpp=true` 的 hold 发票。`A` 以 `max_parts=4` 调用 `send_payment` 后，一片经 `A->D->C` 提交并被 `C` 持单保持 `Inflight`，另一片经 `A->B->C` 依次命中 4 条无出向余额通道返回 `TemporaryChannelFailure` 并耗尽单分片重试上限变为失败，此时 `A` 的付款整体保持 `Inflight`（不终结）且 `C` 发票尚未达到 `Received`。该状态在保留数据目录重启 `A` 后持久保留。
- **双端观察与资金核对**：所有轮询使用单次尝试客户端（`try_count=1`、单次超时 `10s`）。涉及资金的用例在发款前记录每条通道两端（`A`/`B`/`D`/`E`/`C`）的初始 `local_balance`、`remote_balance`、`offered_tlc_balance`、`received_tlc_balance`；结算后分别从发款方、中继方与收款方独立查询 `get_payment`、`get_invoice`、`list_channels(include_closed=true)`，核对总收款额精确等于发票金额、扣款等于发票金额加实际中继转发费、全部通道状态仍为 `ChannelReady` 且无残留活跃 TLC。
- **等待窗口与耗时预算**：每条用例约 `2–4` 分钟（含多节点启停、开通道确认与图同步）。通道就绪与图同步等待上限 `120s`；防抖合并场景显式覆盖 `10s` 全局防抖窗口，尾部扫描等待上限 `45s`；付款与发票终态等待上限 `90s`。不依赖 `60s` 周期维护定时器即可收敛。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `MPPR-01` | - [x] 建立 `A-D-C`、`A-B==4通道==C` 及预建但发款前停机的 `A-E-C`（`2000 CKB`）拓扑，`C` 建 `1000 CKB` hold MPP 发票；`A` 发款至形成「1 片经 D 在途 + 1 片经 B 耗尽失败」后，停 `B/D` 并保留数据目录重启 `A`，先启动并重连 `E`，待 `C` 发票达 `Received` 后恢复 `D` 并由 `C` 凭原像结算（约 3 分钟） | **发起方 A**：重启前及刚重启时 `get_payment` 为 `Inflight`、`C` 发票仍为 `Open`；`E` 重连上线后 `A` 自动补发精确剩余金额的替换分片，`C` 结算后 `A` 变为 `Success` 且原像匹配。**中继 D/E 与收款 C**：`C` 发票先变为 `Received` 再变为 `Paid`，`D-C` 与 `E-C` 两路累计实收精确等于 `1000 CKB`（不超付）；全部通道保持 `ChannelReady`、在途 TLC 归零、各方余额按本金与转发费精确守恒 | 重启后失败分片永久丢失导致 MPP 卡死，或恢复时未扣除已在途分片金额导致超付 | P0 |
| `MPPR-02` | - [x] 在 `MPPR-01` 拓扑上增加无法到达 `C` 的无关节点 `U`（`A-U` `2000 CKB`）；形成 1 片在途 + 1 片失败后停止 `B/D/U/E` 并重启 `A`；先启动并重连 `U`，在 `10s` 内对 `U` 执行两次断连再重连，随后立刻启动并重连 `E`（位于首次扫描后的 `10s` 防抖窗口内），待 `C` 达 `Received` 后恢复 `D` 并结算（约 3–4 分钟） | **无关通道先上线阶段**：`U` 首次及连续重连后，`A` 的付款始终保持 `Inflight`（未被提前置为 `Failed`），`C` 发票保持 `Open`。**防抖尾部恢复阶段**：`E` 在防抖窗口内上线后，在 `45s` 内自动触发尾部扫描并补发替换分片，`C` 发票变为 `Received` 并成功结算为 `Paid`，`A` 最终 `Success` 且双端余额精确守恒 | 无关通道先上线误判整笔付款永久失败，或快速重连防抖吞掉随后上线可用通道的尾部恢复 | P0 |
| `MPPR-03` | - [x] 建立 `A-D-C` 与 `A-B==4通道==C`（不预建 `A-E-C`），形成 1 片在途 + 1 片失败后停 `B/D` 并保留数据目录重启 `A`；重启后 `A` 与 `C` 通过 `open_channel` 新建一条 `2000 CKB` 公开通道至双端 `ChannelReady`，待 `C` 达 `Received` 后恢复 `D` 并结算（约 3–4 分钟） | 新通道双端 `ChannelReady` 后自动唤醒待恢复 MPP 付款并补发剩余分片；`C` 发票先达 `Received` 后结算为 `Paid`；`A` 变为 `Success`，`D-C` 与新直连通道合计精确交付 `1000 CKB`，全部通道无残留 TLC 且余额守恒 | 仅依赖既有通道重连才恢复，新建可用通道后付款仍卡死 | P1 |
| `MPPR-04` | - [x] 在 `MPPR-02` 拓扑上形成 1 片在途 + 1 片失败后停止 `B/D/U/E` 并重启 `A`；先启动重连 `E` 使替换分片发出且 `C` 发票到达 `Received`（保持 hold 不结算）后恢复 `D`；等待超过 `12s`（越过防抖窗）后再启动并重连 `U`，观察 `15s` 后由 `C` 结算发票（约 3–4 分钟） | `E` 上线后 `C` 发票进入 `Received`；随后 `U` 上线及 `15s` 观察窗内 `A` 保持 `Inflight` 不报错、`A-U` 与 `A-E` 无新增多余 TLC；结算后 `A` 变为 `Success`，`C` 仅实收精确 `1000 CKB`（不因二次上线事件重复发片或超付），全部通道 TLC 归零 | 剩余待补金额归零后再次收到通道上线事件触发报错失败或重复下发分片 | P1 |
| `MPPR-05` | - [x] 建立 `A-D(600 CKB)-C`、`A-B(600 CKB)==8通道==C` 及发款前停机的 `A-E(4000 CKB)-C` 拓扑；`C` 新建两张独立 `1000 CKB` hold MPP 发票，`A` 先使付款 1 进入 1 片在途 + 1 片失败后再加开第二条 `A-D(600 CKB)` 通道使付款 2 也进入 1 片在途 + 1 片失败；停 `B/D` 并重启 `A` 后先启动重连 `E`，待两张发票均达 `Received` 后恢复 `D`，先仅结算发票 1 并观察 `10s` 后再结算发票 2（约 4 分钟） | 重启并重连 `E` 后，两笔付款均自动补齐剩余分片且两张发票均到达 `Received`；先结算发票 1 时付款 1 变为 `Success` 而付款 2 仍保持 `Inflight` 且不受干扰；随后结算发票 2 时付款 2 也变为 `Success`，`C` 累计实收精确 `2000 CKB`，各通道余额守恒、无残留 TLC | 多笔待恢复 MPP 并发时共享防抖或清理逻辑互相干扰，导致漏恢复或提前清理他笔记录 | P1 |
| `MPPR-06` | - [ ] 建立 `MPPR-01` 拓扑，覆盖两个子场景：(a) `A` 以短 `timeout=5s` 支付长有效期 hold 发票，形成 1 片在途 + 1 片失败后等待 `8s`（超过 `timeout`）再重启 `A` 并重连 `E`；(b) `C` 建短有效期发票（如 `expiry=20s`），形成同样前置态后等待发票自然过期再重启 `A` 并重连 `E`（约 3–4 分钟） | `待确认：已超过调用方 timeout 或发票已过期时重启并恢复通道，是否应在本地直接终止而不向 E/C 下发替换分片（当前 PR #1900 实证：子场景 a 仍会发出替换分片并在结算后完成扣款；子场景 b 仍会向网络发出新分片，直至 C 返回 InvoiceExpired 才失败）` | 重启恢复绕过调用方超时期限或已过期发票，在过期后仍锁定资金甚至意外扣款 | P0 |
| `MPPR-07` | - [ ] 建立 `A-D-C`、`A-B-C`（单条正常通道）及预建停机的 `A-E-C`；`C` 建 `1000 CKB` hold MPP 发票，`A` 发款使两片在途，随后停掉 `D` 保持 `A->D` 分片在途，由 `C` 调用 `cancel_invoice` 使 `A->B->C` 分片收到永久错误 `InvoiceCancelled` 失败；保留数据目录重启 `A`，再启动重连 `E` 并观察 `15s`（约 3 分钟） | `待确认：分片因永久性业务错误（InvoiceCancelled）失败后重启，重连 E 是否应禁止再发出替换分片（当前 PR #1900 实证：重启后仍将其视为可恢复并在 E 上线时经 A->E->C 向 C 补发无效替换分片）` | 永久性失败分片在重启后被误当成临时故障反复重试，持续锁定流动性和骚扰收款端 | P0 |
| `MPPR-08` | - [ ] 建立 `A-D-C`、`A-B==4通道==C` 以及由 `C` 单边出资 `2000 CKB` 的 `A-C` 通道（`A` 侧初始本地余额为 0）；形成 1 片在途 + 1 片失败后重启 `A` 并重连 `C`（此时 `A-C` 上线但 `A` 侧余额为 0，无法补发）；等待超过 `12s` 后由 `C` 向 `A` 发起 `1000 CKB` keysend 入账付款使 `A-C` 本地余额充足，继续观察 `20s`（约 3 分钟） | `待确认：已上线通道通过入账结算获得足够出向余额后，是否应自动唤醒待恢复 MPP 并补发替换分片（当前 PR #1900 实证仅监听通道上线事件，入账余额变更不唤醒恢复，C 发票仍停留在 Open、A 仍缺替换分片）` | 通道原本已在线仅因余额不足被推迟，入账补足流动性后付款仍长期挂起无法自动完成 | P1 |
| `MPPR-09` | - [ ] 建立 `A-D-C`（`D-C` 设高费率使在途片 1 消耗大部分手续费预算）、`A-B==4通道==C`、高费率低容量绕路 `A --(400 CKB)--> X --(高费率)--> C`、无关高余额通道 `A-U`，以及发款前停机的零费率直连 `A-C`；`A` 带 `max_fee_amount` 发起 `1000 CKB` MPP 至形成 1 片在途 + 1 片失败后重启 `A`，先重连 `U` 与 `X`（绕路先上线），观察后再启动重连 `C`（约 3–4 分钟） | `待确认：高费率绕路先于零费率直连通道上线时，是否应推迟恢复待零费率通道上线后完成付款（当前 PR #1900 实证在绕路先上线时即因 max_fee_amount is too low for selected route 将整笔付款永久置为 Failed，即使随后零费率直连通道上线也无法再恢复）` | 推迟错误白名单过窄或容量探测未扣减已消耗手续费预算，导致绕路先上线直接杀死可恢复付款 | P1 |
| `MPPR-10` | - [ ] 建立 `MPPR-01` 拓扑并使 `A` 形成「1 片经 `A-D(600 CKB)` 满额在途 + 1 片经 `B` 耗尽失败」，停 `B` 后保持 `D` 在线并重启 `A`；`A` 重启后先重连已满额的 `D`（先于 `E` 上线或先于 `open_channel` 新建 `A-C` 通道），随后再启动重连 `E`（或新建 `A-C`）并观察 `C` 能否达 `Received` 并完成结算（约 3 分钟） | `待确认：满额在途通道 D 先于备选通道 E 或新建通道重连上线时，节点是否应准确扣减在途 TLC 余额（或保持推迟语义）而不在 20ms 后永久杀死整笔付款（当前 PR #1900 真实节点实测：channel.rs:8316 上报未扣减 offered_tlc_balance 的本地余额，触发 TlcAmountExceedLimit 后转入 defer=false 的 20ms 重试直接把 session.status 置为 Failed，导致后续 E 或新建通道永远无法恢复）` | 健康在途通道在重启后先于备选或新建通道重连时，因图余额未扣减在途 TLC 并丢失推迟标志导致 PR #1900 恢复机制彻底失效 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- MPP 重启后失败分片恢复（PR #1900）
  - 正向恢复与真多片资金守恒
    - 1 片在途 + 1 片临时失败耗尽后重启，备选通道重连仅补发精确剩余金额并守恒结算：MPPR-01 [primary] -> SPEC-01
    - 重启后通过新建通道变为就绪唤醒恢复并守恒结算：MPPR-03 [primary] -> SPEC-01
  - 边界与防抖合并
    - 无关通道先上线并在 10s 防抖窗内多次重连不误判失败，随后可用通道上线经尾部扫描恢复：MPPR-02 [primary] -> SPEC-02
    - 已上线通道初始余额不足，随后入账补足余额的唤醒边界：MPPR-08 [primary] -> SPEC-06
    - 高费率低容量绕路先于零费率直连通道上线时的 `max_fee_amount` 推迟边界：MPPR-09 [primary] -> SPEC-07
    - 满额在途通道先于备选或新建通道重连上线时的余额上报与推迟边界：MPPR-10 [primary] -> SPEC-08
    - 精确寻路调用次数防抖计量：[not_applicable] — 不符合用例偏好：内部寻路计数器无公开 RPC 可观测，已由上游 Rust 测试 `mpp_recovery_scan_coalesces_up_events_without_losing_trailing_retry` 与 `repeated_unrelated_channel_up_does_not_repeat_mpp_pathfinding` 覆盖到位。
    - 20ms 内存重试定时器未触发即强杀进程窗口：[not_applicable] — 不符合用例偏好：依赖无外部屏障的 20ms 内部定时器竞态；上游 Rust 测试 `test_restart_replaces_failed_mpp_part_with_original_first_hop_offline` 已覆盖单分片退化场景，建议向上游补充真多分片拆分回归。
  - 并发与交错
    - 替换分片已在途（剩余金额归零）时再次收到其他通道上线不重复发片、不报错失败：MPPR-04 [primary] -> SPEC-03
    - 多笔并发待恢复 MPP 独立恢复与独立结算互不干扰：MPPR-05 [primary] -> SPEC-03
    - 重启时失败分片仍有未清理通道移除回执（`attempt_has_channel_work` 为真），启动后清理完成漏注册待恢复集合：[not_applicable] — 不符合用例偏好：黑盒无法稳定卡在付款写盘与通道清回执的瞬态崩溃窗口；Rust 实证（POC-3C）已确认存在真实漏恢复缺陷且上游 PR #1900 测试未覆盖，须向上游提 comment 要求修复并补充 Rust 测试。
    - 重启时同时含已失败分片与重试中分片，单条小容量通道先重连触发 `ChannelReady` 提前杀死整笔付款：[not_applicable] — 不符合用例偏好：黑盒难以稳定持久化混合态且受单通道重连次序约束；Rust 实证（POC-6）已确认存在真实缺陷且上游 PR #1900 测试未覆盖，须向上游提 comment 要求修复并补充 Rust 测试。
  - 负向与安全边界
    - 超过调用方 `timeout` 或发票已过 `expiry` 后重启并恢复通道：MPPR-06 [primary] -> SPEC-04
    - 分片因永久性业务错误（`InvoiceCancelled`）失败而另一片仍在途时重启：MPPR-07 [primary] -> SPEC-05
    - Trampoline 转发 MPP 中绕路触发上游费率/到期预算不足导致提前失败：[not_applicable] — 上游作者在 PR #1900 评审中已明确该场景为罕见边缘暂保持现状，按项目规则记录为已知风险并交由上游决策，不单独构造脆弱黑盒用例。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：重启后可恢复的失败 MPP 分片在可用通道就绪时精确补发并守恒结算
- Condition: MPP 付款存在已失败且无未完成通道工作的分片，会话处于非终态且仍有剩余待付金额与重试预算，节点保留数据目录重启后出现可达收款方的自有通道上线（重连或新建就绪）。
- Expected: 节点仅按剩余未付金额补发替换分片（扣除已在途或已成功分片，绝不超付），收款方凑齐总额并结算后付款变为 `Success`，各方余额按发票金额与实际转发费精确守恒，无残留活跃 TLC 或强制关闭。
- Observable: 发起方 `get_payment`、收款方 `get_invoice`、发款方/中继方/收款方各自的 `list_channels(include_closed=true)` 余额与 `pending_tlcs`。
- Basis: `nervosnetwork/fiber` PR #1900（#1856）核心需求与 `network.rs` / `payment.rs` / `channel.rs` 启动恢复及新建通道就绪路径。
- Source: explicit
- Testing: required

### SPEC-02：无关通道上线不提前判失败，防抖合并后不丢失后续可用通道的恢复
- Condition: 满足 `SPEC-01` 启动登记条件后，先有一个或多个无法到达收款方的无关自有通道上线或连续抖动重连，随后在 10 秒防抖窗口内有可达收款方的通道上线。
- Expected: 无关通道上线因无可用路由被推迟，不得将付款提前标记为 `Failed`；10 秒防抖窗口结束后自动执行尾部扫描并补发替换分片完成付款。
- Observable: 无关通道重连后的 `get_payment` 状态保持非终态，可用通道上线后在尾部扫描窗口内收款方 `get_invoice` 转为 `Received` 并最终完成支付。
- Basis: `nervosnetwork/fiber` PR #1900 commit 2（`3fe8595e`）防抖与 `defer_unavailable_route` 契约。
- Source: explicit
- Testing: required

### SPEC-03：替换分片已在途或多笔并发恢复时保持幂等与会话隔离
- Condition: 待恢复 MPP 付款的替换分片已发出且处于在途态（剩余金额归零），随后再次收到其他自有通道上线事件；或同时存在多笔满足 `SPEC-01` 的独立 MPP 付款待恢复。
- Expected: 剩余金额归零后再次收到通道上线不得重复下发多余分片，也不得将正在途付款置为失败；多笔待恢复付款各自独立补发与独立结算，单笔结束不影响他笔状态与资金。
- Observable: 各付款独立的 `get_payment`、各发票独立的 `get_invoice`、通道 `pending_tlcs` 数量与最终双端余额守恒。
- Basis: `crates/fiber-types/src/payment.rs` `allow_more_attempts`（`remain_amount == 0` 守卫）与 `network.rs` `pending_mpp_recoveries` 按会话键独立清理逻辑，经本机 Rust 实证（POC-2）确认。
- Source: explicit
- Testing: required

### SPEC-04：支付超时（`timeout`）或发票过期（`expiry`）后的重启恢复边界
- Condition: 满足 `SPEC-01` 的 MPP 付款在重启并迎来可用通道时，已超过调用方设置的 `timeout` 或发票本身的 `expiry`。
- Expected: 待确认：应禁止在已超过调用方期限或发票过期后继续向网络发出替换分片或完成扣款（当前 PR #1900 源码未校验 `timeout` 与 `invoice.is_expired()`，实证 POC-1A 发生过期后仍成功扣款、POC-1B 发生发票过期后仍下发网络分片）。
- Observable: 发起方 `get_payment` 终态与错误信息、收款方余额变化与发票状态、中继/收款通道是否产生新的 TLC 承诺推进。
- Basis: PR #1900 Codex 安全评审意见（针对 `b09bcbeb`）与本机 Rust 实证（POC-1A、POC-1B）。
- Source: observation
- Testing: required

### SPEC-05：永久性错误失败分片在重启后不应被当作临时故障恢复
- Condition: 多片 MPP 中一片仍在途、另一片因永久性错误（如 `InvoiceCancelled`、`IncorrectOrUnknownPaymentDetails`）失败且会话未终结，节点随后重启并迎来新通道上线。
- Expected: 待确认：永久性失败分片不应在重启后被继续替换重试（当前 PR #1900 因未持久化区分永久失败与临时重试耗尽，实证 POC-3B 会在重启后继续下发无效替换分片）。
- Observable: 重启并重连备选通道后，备选通道是否新增该哈希的 TLC 承诺推进，及收款方日志是否再次收到该已取消发票的 TLC。
- Basis: PR #1900 源码审计（`set_attempt_fail_with_error` 与 `can_recover_failed_mpp_part`）及本机 Rust 实证（POC-3B）。
- Source: observation
- Testing: required

### SPEC-06：已上线通道入账增加余额时的恢复唤醒边界
- Condition: 重启后可达通道已处于上线状态但本地出向余额不足而被推迟恢复；此后该通道通过入账付款结算获得充足出向余额，期间无任何通道断连重连或新开通道。
- Expected: 待确认：入账补足余额后是否应自动唤醒待恢复 MPP（当前 PR #1900 仅监听通道上线事件而不监听余额更新事件，实证 POC-4B 确认入账后不会唤醒）。
- Observable: 入账付款完成后发款方通道 `local_balance` 已大于待补金额，持续观察收款方发票状态与通道是否出现替换分片 TLC。
- Basis: `channel.rs`（入账结算触发 `Updated` 而非 `Up`）、`network.rs`（仅 `is_up` 触发扫描）源码审计及本机 Rust 实证（POC-4B）。
- Source: observation
- Testing: required

### SPEC-07：带 `max_fee_amount` 约束时高费率绕路先上线的推迟边界
- Condition: 满足 `SPEC-01` 且设置了 `max_fee_amount` 的多片 MPP 付款（在途片已消耗部分手续费预算），重启后一条容量小于剩余金额且高费率的绕路先于零费率直连通道上线。
- Expected: 待确认：应推迟恢复并等待零费率通道上线后完成付款，不得因绕路先上线提前将整笔付款永久标记为 `Failed`（当前 PR #1900 实证 POC-5 因容量探测误用总手续费上限且推迟白名单未纳入该错误，会直接将付款永久置为 `Failed`）。
- Observable: 绕路先上线后发起方 `get_payment` 是否被提前置为 `Failed` 及 `failed_error`，以及随后零费率直连通道上线后能否完成付款。
- Basis: `graph.rs`（`probe_max_capacity_for_route` 使用总 `max_fee_amount`）、`payment.rs`（`defer_unavailable_route` 窄白名单）源码审计及本机 Rust 实证（POC-5）。
- Source: observation
- Testing: required

### SPEC-08：满额在途通道先于备选或新建通道重连时的恢复保持边界
- Condition: 真 2 分片 MPP（1 片满额在途于健康通道 `D`，1 片在 `B` 耗尽失败）重启后，承载满额在途分片的健康通道 `D` 先于备选通道 `E` 或新建通道重连上线。
- Expected: 待确认：满额在途通道 `D` 重连上线时应准确扣减 `offered_tlc_balance`（或保持推迟恢复语义），不得将剩余分片错误路由至已满额的 `D` 后转入 `defer_unavailable_route=false` 的 `20ms` 重试而永久杀死付款，须在随后 `E` 上线或新建通道就绪时完成恢复与结算（当前 PR #1900 真实节点实测失败）。
- Observable: `D` 先重连上线后，后续 `E` 重连或新建 `A-C` 通道就绪时收款方 `get_invoice` 能否转为 `Received` 并完成结算，及发起方节点日志是否出现 `TlcAmountExceedLimit` 与 `Status: Failed`。
- Basis: `channel.rs:8316`（`get_local_channel_update_info()` 上报 `to_local_amount` 未扣减 `offered_tlc_balance`）、`payment.rs:2151`（`RecoverFailedMpp` 触发的替换分片失败后落入常规 `RetrySendPayment` 且 `defer_unavailable_route=false`）源码审计与真实 `release` 节点实证复现。
- Source: observation
- Testing: required

## 验证设计

- **独立预期**：每条用例的发票金额、原像与 `payment_hash` 由测试进程独立生成；资金守恒基线由发款前各节点独立快照 `list_channels` 计算，预期扣款额按发票金额加实际中继路由费率独立公式核算，不以发款方 `get_payment` 单方状态代替收款方发票状态与多端通道余额核对。
- **实际入口与观察**：自动化用例位于 `test_cases/fiber/devnet/send_payment/mpp/test_mpp_restart_recovery.py`，直接复用到现有 `Makefile` 与 `fiber.yml` 的 `fiber_test_send_payment_mpp` 套件入口，不新建独立脚本。全部驱动经由公开 JSON-RPC（`open_channel`、`new_invoice`、`send_payment`、`settle_invoice`、`cancel_invoice`、`disconnect_peer`、`connect_peer`）与真实进程启停（`stop`/`start`），不使用任何私有 RPC 或 RocksDB 直接读写。
- **黑盒可测性分级（按 `AGENTS.md` 集成无法覆盖项跟进规则）**：
  - **A 类（可在 `fiber-py-integration-test` 稳定长期黑盒回归）**：`MPPR-01`～`MPPR-05`（核心正向、防抖合并、新开通道唤醒、在途二次上线幂等、并发隔离）已在 PR #1900 `release` 构型上实现并验证；`MPPR-06`～`MPPR-10` 同样可稳定纯黑盒构造，但均涉及上游尚未修复的缺陷或待决契约，保留为 `待确认` 待 owner 确认与上游处置后再自动化。
  - **B 类（无法在黑盒稳定覆盖的内部路径及上游核查结论）**：
    1. *重启时失败分片仍有 `remove_effects`、启动后清理完成漏注册*（纯内部状态转换缺陷，POC-3C 已实证）— 上游 PR #1900 Rust 测试**未覆盖**，建议向上游 PR #1900 评论要求修复并补 Rust 测试。
    2. *重启时 `Failed + Retrying` 混合态下 `ChannelReady` (`defer=false`) 提前杀死付款*（纯内部路径交互缺陷，POC-6 已实证）— 上游 PR #1900 Rust 测试**未覆盖**，建议向上游 PR #1900 评论要求修复并补 Rust 测试。
    3. *`20ms` 内存重试定时器崩溃窗口* — 上游 `test_restart_replaces_failed_mpp_part_with_original_first_hop_offline` 仅测单分片全额失败退化场景，建议向上游评论补充真多分片拆分回归。
    4. *精确寻路计数防抖验证* — 纯内部计数器，上游 2 个 `network::tests` 测试已覆盖到位，无需补充黑盒或上游追问。
    5. *Trampoline 转发 MPP 窄白名单边缘* — 上游作者已明确评估为罕见 corner case 暂保持现状，记为已知边界风险。
- **证明边界**：黑盒层通过「hold 持单在途片 ＋ 4 条 0 出向余额中继通道耗尽片」稳定建立与真实故障等价的持久化分片状态，证明端到端用户可观察恢复行为与多端资金守恒；内部 `pending_mpp_recoveries` 集合内容、寻路调用次数与微秒级崩溃窗口由上游 Rust 单元测试互补证明。
